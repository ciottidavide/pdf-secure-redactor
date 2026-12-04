"""User-facing error translation with privacy-safe technical details."""

from __future__ import annotations

import errno
from dataclasses import dataclass

from pdf_secure_redactor.i18n import tr


@dataclass(frozen=True, slots=True)
class UserFacingError:
    """A clear summary plus an optional diagnostic for the local details pane."""

    title: str
    summary: str
    suggestion: str = ""
    technical: str = ""

    @property
    def message(self) -> str:
        return (
            f"{self.summary}\n\n{self.suggestion}" if self.suggestion else self.summary
        )


def to_user_error(
    error: BaseException,
    operation: str | None = None,
) -> UserFacingError:
    """Map low-level PDF and OS failures to language suitable for end users."""

    if operation is None:
        operation = tr("op_generic")
    raw = str(error).strip() or error.__class__.__name__
    lowered = raw.casefold()
    technical = f"{error.__class__.__name__}: {raw}"[:2000]

    if isinstance(error, FileNotFoundError):
        return UserFacingError(
            tr("err_not_found_title"),
            tr("err_not_found_summary"),
            tr("err_not_found_suggestion"),
            technical,
        )
    if isinstance(error, PermissionError) or any(
        token in lowered
        for token in ("password", "encrypted", "authentication", "permission")
    ):
        return UserFacingError(
            tr("err_protected_title"),
            tr("err_protected_summary"),
            tr("err_protected_suggestion"),
            technical,
        )
    if "annot" in lowered and any(
        token in lowered for token in ("parent", "orphan", "xref", "damaged")
    ):
        return UserFacingError(
            tr("err_annot_title"),
            tr("err_annot_summary"),
            tr("err_annot_suggestion"),
            technical,
        )
    if any(
        token in lowered
        for token in (
            "cannot open broken",
            "filedataerror",
            "xref table",
            "invalid pdf",
            "pdf non valido",
            "damaged pdf",
        )
    ):
        return UserFacingError(
            tr("err_broken_title"),
            tr("err_broken_summary"),
            tr("err_broken_suggestion"),
            technical,
        )
    if isinstance(error, MemoryError):
        return UserFacingError(
            tr("err_memory_title"),
            tr("err_memory_summary", operation=operation),
            tr("err_memory_suggestion"),
            technical,
        )
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return UserFacingError(
            tr("err_disk_title"),
            tr("err_disk_summary", operation=operation),
            tr("err_disk_suggestion"),
            technical,
        )
    if isinstance(error, ValueError):
        return UserFacingError(
            tr("err_invalid_title"),
            raw,
            tr("err_invalid_suggestion"),
            technical,
        )
    return UserFacingError(
        tr("op_failed"),
        tr("err_generic_summary", operation=operation),
        tr("err_generic_suggestion"),
        technical,
    )
