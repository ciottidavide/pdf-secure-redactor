"""Local product information displayed by the desktop app."""

from __future__ import annotations

from importlib.metadata import distribution
from pathlib import Path


COPYRIGHT_OWNER = "Davide Ciotti"
COPYRIGHT = f"Copyright © 2026 {COPYRIGHT_OWNER}"
SOURCE_URL = ""


def author_name() -> str:
    """Return the author's display name shown in the About dialog."""

    return COPYRIGHT_OWNER


def license_text() -> str:
    """Read the application license from the installation."""

    return _legal_text("LICENSE")


def third_party_notices() -> str:
    """Read the third-party notices shipped with the application."""

    return _legal_text("THIRD_PARTY_NOTICES.txt")


def _legal_text(filename: str) -> str:
    package_dir = Path(__file__).resolve().parents[1]
    bundled = package_dir / filename
    if bundled.is_file():
        return bundled.read_text(encoding="utf-8")

    checkout = package_dir.parent
    if (checkout / "pyproject.toml").is_file():
        return (checkout / filename).read_text(encoding="utf-8")

    installed = distribution("pdf-secure-redactor")
    for path in installed.files or ():
        if path.name == filename and any(
            part.endswith(".dist-info") for part in path.parts
        ):
            return installed.locate_file(path).read_text(encoding="utf-8")
    raise FileNotFoundError(filename)
