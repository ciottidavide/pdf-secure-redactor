"""Shared, dependency-free data models used by the application."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

RectTuple = tuple[float, float, float, float]


def utc_now_iso() -> str:
    """Return an ISO-8601 timestamp suitable for reports and logs."""

    return datetime.now(UTC).isoformat(timespec="seconds")


def _normalise_rect(value: Sequence[float]) -> RectTuple:
    if len(value) != 4:
        raise ValueError("A rectangle must contain exactly four coordinates")
    x0, y0, x1, y1 = (float(item) for item in value)
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    if x1 <= x0 or y1 <= y0:
        raise ValueError("A redaction rectangle must have a positive area")
    return x0, y0, x1, y1


@dataclass(slots=True)
class RedactionArea:
    """A redaction rectangle in PDF points on a zero-based page index."""

    page_index: int
    rect: RectTuple | Sequence[float]
    kind: str = "possible_redaction"
    confidence: float = 0.5
    source: str = "automatic"
    selected: bool = True
    identifier: str = field(default_factory=lambda: uuid4().hex)
    notes: str = ""
    source_object_xref: int | None = None
    #: Fill applied in the exported PDF. White by default: the content
    #: underneath is destroyed either way, and printing wastes no ink.
    fill_color: tuple[float, float, float] = (1.0, 1.0, 1.0)

    def __post_init__(self) -> None:
        self.page_index = int(self.page_index)
        if self.page_index < 0:
            raise ValueError("page_index cannot be negative")
        self.rect = _normalise_rect(self.rect)
        self.confidence = max(0.0, min(1.0, float(self.confidence)))
        components = tuple(float(value) for value in self.fill_color)
        if len(components) != 3:
            raise ValueError("fill_color must contain three RGB components")
        self.fill_color = tuple(max(0.0, min(1.0, value)) for value in components)
        if self.source_object_xref is not None:
            self.source_object_xref = int(self.source_object_xref)
            if self.source_object_xref <= 0:
                self.source_object_xref = None

    @property
    def page_number(self) -> int:
        """Human-friendly, one-based page number."""

        return self.page_index + 1

    @property
    def width(self) -> float:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> float:
        return self.rect[3] - self.rect[1]

    @property
    def area(self) -> float:
        return self.width * self.height

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["rect"] = list(self.rect)
        data["fill_color"] = list(self.fill_color)
        data["page_number"] = self.page_number
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RedactionArea":
        payload = dict(data)
        payload.pop("page_number", None)
        for key in ("rect", "fill_color"):
            if isinstance(payload.get(key), list):
                payload[key] = tuple(payload[key])
        return cls(**payload)


@dataclass(slots=True)
class DocumentAnalysis:
    """Facts collected during the non-destructive inspection of a source PDF."""

    source_path: Path | str
    page_count: int
    file_size_bytes: int = 0
    duration_seconds: float = 0.0
    is_encrypted: bool = False
    is_signed: bool = False
    has_text: bool = False
    is_scanned: bool = False
    has_javascript: bool = False
    attachments: list[str] = field(default_factory=list)
    layers_count: int = 0
    image_count: int = 0
    annotation_count: int = 0
    vector_drawing_count: int = 0
    incremental_revisions: int = 1
    metadata: dict[str, str] = field(default_factory=dict)
    redaction_areas: list[RedactionArea] = field(default_factory=list)
    removable_annotation_xrefs: dict[int, list[int]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    analyzed_at: str = field(default_factory=utc_now_iso)
    source_sha256: str = ""

    def __post_init__(self) -> None:
        self.source_path = Path(self.source_path)
        self.page_count = int(self.page_count)
        self.file_size_bytes = int(self.file_size_bytes)
        self.removable_annotation_xrefs = {
            int(page): sorted({int(xref) for xref in xrefs if int(xref) > 0})
            for page, xrefs in self.removable_annotation_xrefs.items()
        }

    @property
    def path(self) -> Path:
        return self.source_path

    @property
    def file_size(self) -> int:
        return self.file_size_bytes

    @property
    def has_attachments(self) -> bool:
        return bool(self.attachments)

    @property
    def has_layers(self) -> bool:
        return self.layers_count > 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["source_path"] = str(self.source_path)
        data["redaction_areas"] = [area.to_dict() for area in self.redaction_areas]
        return data

    def to_safe_dict(self) -> dict[str, Any]:
        """Serialise analysis facts without copying sensitive metadata values."""

        data = self.to_dict()
        data["source_path"] = "[sorgente omesso]"
        data.pop("source_sha256", None)
        data["metadata"] = {
            "value_count": sum(bool(value) for value in self.metadata.values()),
        }
        data["attachments"] = {"count": len(self.attachments)}
        for area in data["redaction_areas"]:
            area["notes"] = ""
        return data


@dataclass(slots=True)
class ProcessingOptions:
    """Options controlling the destructive redaction pass."""

    maximum_security: bool = False
    dpi: int = 300
    ocr: bool = False
    redaction_color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    remove_metadata: bool = True
    minimum_security_score: int = 95

    def __post_init__(self) -> None:
        self.dpi = max(72, min(600, int(self.dpi)))
        self.minimum_security_score = max(
            95, min(100, int(self.minimum_security_score))
        )
        if len(self.redaction_color) != 3:
            raise ValueError("redaction_color must contain three RGB components")
        self.redaction_color = tuple(
            max(0.0, min(1.0, float(component))) for component in self.redaction_color
        )

    @property
    def maximum_security_mode(self) -> bool:
        return self.maximum_security


@dataclass(slots=True)
class ProcessingStats:
    """Metrics emitted by the PDF transformation pipeline."""

    input_path: Path | str
    output_path: Path | str | None
    pages_processed: int
    redactions_applied: int
    input_size: int = 0
    output_size: int = 0
    duration_seconds: float = 0.0
    maximum_security_mode: bool = False
    text_replacements_applied: int = 0
    text_boxes_applied: int = 0
    images_applied: int = 0
    source_annotations_removed: int = 0
    page_structure_modified: bool = False
    pdfa_profile: str = ""
    pdfa_valid: bool = False
    sanitized_items: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.input_path = Path(self.input_path)
        if self.output_path is not None:
            self.output_path = Path(self.output_path)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["input_path"] = str(self.input_path)
        data["output_path"] = (
            str(self.output_path) if self.output_path is not None else None
        )
        return data


@dataclass(slots=True)
class SecurityCheck:
    """One weighted check contributing to the final security score."""

    key: str
    title: str
    passed: bool
    weight: int
    detail: str
    severity: str = "warning"
    evidence: list[str] = field(default_factory=list)
    explanation: str = ""
    remediation: str = ""
    locations: list[str] = field(default_factory=list)
    skipped: bool = False

    @property
    def outcome(self) -> str:
        if self.skipped:
            return "not_applicable" if self.passed else "not_checked"
        return "passed" if self.passed else "failed"

    @property
    def awarded_points(self) -> int:
        return self.weight if self.passed else 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["awarded_points"] = self.awarded_points
        data["outcome"] = self.outcome
        return data


@dataclass(slots=True)
class SecurityReport:
    """Result of the post-processing verification battery."""

    score: int
    checks: list[SecurityCheck]
    threshold: int = 95
    grade: str = ""
    status: str = ""
    output_path: Path | str | None = None
    warnings: list[str] = field(default_factory=list)
    generated_at: str = field(default_factory=utc_now_iso)
    stats: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.score = max(0, min(100, int(round(self.score))))
        self.threshold = max(95, min(100, int(self.threshold)))
        if self.output_path is not None:
            self.output_path = Path(self.output_path)
        if not self.grade:
            self.grade = grade_for_score(self.score)
        if not self.status:
            self.status = "SICURO" if self.is_safe else "ATTENZIONE"

    @property
    def is_safe(self) -> bool:
        return self.score >= self.threshold and all(
            check.passed for check in self.checks if check.severity == "critical"
        )

    @property
    def safe(self) -> bool:
        return self.is_safe

    @property
    def failed_checks(self) -> list[SecurityCheck]:
        return [check for check in self.checks if not check.passed]

    @property
    def check_coverage(self) -> dict[str, int]:
        counts = dict.fromkeys(("passed", "failed", "not_applicable", "not_checked"), 0)
        for check in self.checks:
            counts[check.outcome] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["output_path"] = (
            str(self.output_path) if self.output_path is not None else None
        )
        data["checks"] = [check.to_dict() for check in self.checks]
        data["check_coverage"] = self.check_coverage
        data["is_safe"] = self.is_safe
        return data


@dataclass(frozen=True, slots=True)
class RedactionComparison:
    """In-memory crops and the outline in normalized image coordinates."""

    page_number: int
    before_png: bytes | None = field(default=None, repr=False)
    after_png: bytes | None = field(default=None, repr=False)
    outline: RectTuple | None = None


@dataclass(slots=True)
class ProcessingResult:
    """Aggregate returned to the GUI after a complete processing run."""

    input_path: Path | str
    output_path: Path | str | None
    analysis: DocumentAnalysis
    stats: ProcessingStats
    security_report: SecurityReport
    report_json_path: Path | str | None = None
    report_text_path: Path | str | None = None
    simulated: bool = False
    #: Kept so the report can still be written after the fact, on request.
    page_provenance: list[dict[str, Any]] = field(default_factory=list)
    # Keep visual crops out of both the serialized result and its repr.
    redaction_comparisons: tuple[RedactionComparison, ...] = field(
        default_factory=tuple, repr=False
    )

    def __post_init__(self) -> None:
        self.input_path = Path(self.input_path)
        if self.output_path is not None:
            self.output_path = Path(self.output_path)
        if self.report_json_path is not None:
            self.report_json_path = Path(self.report_json_path)
        if self.report_text_path is not None:
            self.report_text_path = Path(self.report_text_path)

    @property
    def completed(self) -> bool:
        return self.security_report.is_safe

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_path": str(self.input_path),
            "output_path": (
                str(self.output_path) if self.output_path is not None else None
            ),
            "analysis": self.analysis.to_safe_dict(),
            "stats": self.stats.to_dict(),
            "security_report": self.security_report.to_dict(),
            "report_json_path": (
                str(self.report_json_path)
                if self.report_json_path is not None
                else None
            ),
            "report_text_path": (
                str(self.report_text_path)
                if self.report_text_path is not None
                else None
            ),
            "simulated": self.simulated,
        }


def grade_for_score(score: int) -> str:
    """Return the public grade used in the final report."""

    if score >= 98:
        return "A+"
    if score >= 95:
        return "A"
    if score >= 90:
        return "B"
    if score >= 80:
        return "C"
    if score >= 70:
        return "D"
    return "F"


def selected_areas(areas: Iterable[RedactionArea]) -> list[RedactionArea]:
    """Materialise only enabled redaction areas."""

    return [area for area in areas if area.selected]
