from __future__ import annotations

import pytest

from pdf_secure_redactor.models import (
    ProcessingOptions,
    RedactionArea,
    SecurityCheck,
    SecurityReport,
)


def test_redaction_area_normalises_coordinates() -> None:
    area = RedactionArea(page_index=0, rect=(20, 30, 10, 5), confidence=2)

    assert area.rect == (10.0, 5.0, 20.0, 30.0)
    assert area.page_number == 1
    assert area.confidence == 1.0
    assert area.area == 250


def test_invalid_area_is_rejected() -> None:
    with pytest.raises(ValueError):
        RedactionArea(page_index=0, rect=(1, 1, 1, 3))


def test_critical_failure_prevents_safe_status() -> None:
    report = SecurityReport(
        score=100,
        checks=[
            SecurityCheck(
                key="recoverable_text",
                title="Testo recuperabile",
                passed=False,
                weight=0,
                detail="Trovato",
                severity="critical",
            )
        ],
    )

    assert report.is_safe is False
    assert report.status == "ATTENZIONE"


def test_minimum_security_threshold_cannot_be_lowered_below_95() -> None:
    assert ProcessingOptions(minimum_security_score=0).minimum_security_score == 95
    report = SecurityReport(score=1, checks=[], threshold=0)
    assert report.threshold == 95
    assert report.is_safe is False
    assert report.status == "ATTENZIONE"
