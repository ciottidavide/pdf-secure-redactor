from __future__ import annotations

import json
import os
from io import BytesIO
from pathlib import Path

import fitz
import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QPushButton, QTreeWidget

from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import ProcessingOptions, RedactionArea
from pdf_secure_redactor.pdf.editor import PagePlanEntry
from pdf_secure_redactor.ui.widgets import RedactionReviewDialog, SecurityScoreDialog


@pytest.mark.parametrize("simulate", [False, True])
def test_comparison_matches_the_final_page_order_rotation_and_crop(
    tmp_path: Path,
    simulate: bool,
) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "reviewed.pdf"
    rect = (58, 34, 132, 62)
    with fitz.open() as document:
        for colour, rotation in (((1, 0, 0), 90), ((0, 1, 0), 270)):
            page = document.new_page(width=340, height=280)
            page.set_cropbox(fitz.Rect(20, 25, 300, 225))
            page.draw_rect(fitz.Rect(rect), fill=colour, color=None)
            page.set_rotation(rotation)
        document.save(source)

    options = {
        "areas": [
            RedactionArea(1, rect),
            RedactionArea(0, rect),
            RedactionArea(0, (5, 5, 20, 20), selected=False),
        ],
        "options": ProcessingOptions(dpi=96),
        "page_plan": [PagePlanEntry(1, 200, 280), PagePlanEntry(0, 200, 280)],
        "visual_review": True,
    }
    service = RedactionService()
    if simulate:
        result = service.simulate(source, **options)
        assert list(tmp_path.iterdir()) == [source]
    else:
        result = service.process(source, output, write_reports=True, **options)
        assert result.output_path == output
        assert result.report_json_path is not None
        report = json.loads(result.report_json_path.read_text(encoding="utf-8"))
        assert report["security_report"]["stats"]["redactions_requested"] == 2
        assert "before_png" not in json.dumps(report)
    assert result.completed
    assert "redaction_comparisons" not in result.to_dict()

    comparisons = result.redaction_comparisons
    assert [comparison.page_number for comparison in comparisons] == [1, 2]
    for comparison, colour in zip(comparisons, ((0, 255, 0), (255, 0, 0)), strict=True):
        assert comparison.before_png and comparison.after_png and comparison.outline
        with (
            Image.open(BytesIO(comparison.before_png)) as before,
            Image.open(BytesIO(comparison.after_png)) as after,
        ):
            assert before.size == after.size
            width, height = before.size
            x0, y0, x1, y1 = comparison.outline
            assert 0 < x0 < x1 < 1 and 0 < y0 < y1 < 1
            assert (x1 - x0) * width < (y1 - y0) * height
            center = (int((x0 + x1) * width / 2), int((y0 + y1) * height / 2))
            assert before.getpixel(center) == colour
            assert after.getpixel(center) == (255, 255, 255)


def test_result_opens_review_and_can_switch_between_areas(
    covered_pdf: tuple[Path, RedactionArea, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    source, area, _ = covered_pdf
    result = RedactionService().simulate(
        source,
        [area, RedactionArea(0, (60, 190, 330, 245))],
        ProcessingOptions(dpi=96),
        visual_review=True,
    )
    dialog = SecurityScoreDialog(result)
    review_button = dialog.findChild(QPushButton, "reviewRedactionsButton")
    assert review_button is not None
    visited: list[str] = []

    def inspect_review(review: RedactionReviewDialog) -> int:
        selector = review.findChild(QComboBox, "reviewAreaSelector")
        before = review.findChild(QLabel, "reviewBefore")
        after = review.findChild(QLabel, "reviewAfter")
        assert selector.count() == 2
        for index in range(selector.count()):
            selector.setCurrentIndex(index)
            visited.append(selector.currentText())
            assert not before.pixmap().isNull() and not after.pixmap().isNull()
            assert before.pixmap().size() == after.pixmap().size()
        return 0

    monkeypatch.setattr(RedactionReviewDialog, "exec", inspect_review)
    review_button.click()
    assert visited == [tr("review_area", page=1, number=index) for index in (1, 2)]
    dialog.close()
    application.processEvents()


def test_result_explicitly_marks_a_plan_without_omissis(
    covered_pdf: tuple[Path, RedactionArea, str],
) -> None:
    application = QApplication.instance() or QApplication([])
    source, area, _ = covered_pdf
    area.selected = False
    result = RedactionService().simulate(
        source,
        [area],
        ProcessingOptions(dpi=96),
        visual_review=True,
    )
    dialog = SecurityScoreDialog(result)
    assert dialog.findChild(QLabel, "noRedactionsNote").text() == tr(
        "no_redactions_requested"
    )
    assert dialog.findChild(QPushButton, "reviewRedactionsButton") is None
    assert not result.redaction_comparisons
    tree = dialog.findChild(QTreeWidget)
    skipped = [
        tree.topLevelItem(index).text(0)
        for index, check in enumerate(result.security_report.checks)
        if check.skipped
    ]
    assert skipped == [tr("not_applicable"), tr("not_applicable")]
    dialog.close()
    application.processEvents()
