"""Assemble the offline notices from the exact Windows build inputs."""

from __future__ import annotations

import sys
from importlib.metadata import distribution
from pathlib import Path


def write_notices(
    source: Path,
    destination: Path,
    *,
    python_license: Path | None = None,
    introduction: str | None = None,
) -> None:
    parts = [source / "THIRD_PARTY_NOTICES.txt"]
    parts.extend(sorted((source / "packaging" / "licenses").glob("*.txt")))
    parts.append(python_license or Path(sys.base_prefix) / "LICENSE.txt")
    for package in ("PyMuPDF", "pikepdf", "Pillow", "lxml", "packaging"):
        installed = distribution(package)
        parts.extend(
            installed.locate_file(path)
            for path in installed.files or ()
            if any(part.endswith(".dist-info") for part in path.parts)
            and ("licenses" in path.parts or path.name == "COPYING")
        )

    text = [(introduction or parts[0].read_text(encoding="utf-8")).rstrip()]
    for path in parts[1:]:
        name = (
            path.relative_to(source).as_posix()
            if path.is_relative_to(source)
            else path.name
        )
        text.append(
            f"===== {name} =====\n\n{path.read_text(encoding='utf-8').rstrip()}"
        )
    destination.write_text("\n\n".join(text) + "\n", encoding="utf-8", newline="\n")
