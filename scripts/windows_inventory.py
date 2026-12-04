"""Record the locked inputs and native files of a staged Windows release."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from PyInstaller.archive.readers import CArchiveReader


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def describe(path: Path) -> dict[str, str | int]:
    return {"name": path.name, "bytes": path.stat().st_size, "sha256": sha256(path)}


def write_dependency_sources(cache: Path, manifest: Path, destination: Path) -> None:
    import pikepdf
    import pymupdf
    from PySide6 import __version__ as pyside_version
    from PySide6.QtCore import qVersion

    entries = json.loads(manifest.read_text(encoding="utf-8"))
    required = {
        f"pymupdf-{pymupdf.pymupdf_version}.tar.gz",
        f"mupdf-{pymupdf.mupdf_version}-source.tar.gz",
        f"pikepdf-{pikepdf.__version__}.tar.gz",
        f"qpdf-{pikepdf.__libqpdf_version__}.tar.gz",
        f"pyside-setup-everywhere-src-{pyside_version}.tar.xz",
        f"qtbase-everywhere-src-{qVersion()}.tar.xz",
        f"qtsvg-everywhere-src-{qVersion()}.tar.xz",
    }
    if missing := required - {entry["file"] for entry in entries}:
        raise ValueError(
            f"Sorgenti assenti per le versioni native: {', '.join(sorted(missing))}"
        )

    with ZipFile(destination, "w") as archive:
        archive.write(manifest, "windows-dependency-sources.json")
        for entry in entries:
            path = cache / entry["file"]
            if sha256(path) != entry["sha256"]:
                raise ValueError(
                    f"Sorgente di terze parti con SHA-256 inatteso: {path.name}"
                )
            archive.write(path, path.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path)
    parser.add_argument("source", type=Path)
    parser.add_argument("authenticode", choices=("Valid", "NotSigned"))
    parser.add_argument("--dependency-sources", type=Path)
    args = parser.parse_args()
    lock = args.source / "packaging" / "requirements-windows.lock"
    dependencies = []
    for line in lock.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            requirement, wheel_hash = line.split(" --hash=sha256:", 1)
            name, version = requirement.split("==", 1)
            dependencies.append(
                {"name": name, "version": version, "wheel_sha256": wheel_hash}
            )

    source_paths = {
        path.relative_to(args.source).as_posix(): path
        for path in sorted(args.source.rglob("*"))
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix not in {".pyc", ".pyo"}
    }
    archive = CArchiveReader(str(args.exe))
    entries = {name.replace("\\", "/"): name for name in archive.toc}
    license_entry = entries.get("pdf_secure_redactor/LICENSE")
    if (
        license_entry is None
        or archive.extract(license_entry) != (args.source / "LICENSE").read_bytes()
    ):
        raise ValueError(
            "Il LICENSE nell'eseguibile non corrisponde al file usato per la build."
        )
    notices = archive.extract(entries["pdf_secure_redactor/THIRD_PARTY_NOTICES.txt"])
    notice_text = notices.decode("utf-8")
    expected_notices = [args.source / "THIRD_PARTY_NOTICES.txt"]
    expected_notices.extend((args.source / "packaging" / "licenses").glob("*.txt"))
    for expected in expected_notices:
        if expected.read_text(encoding="utf-8").rstrip() not in notice_text:
            raise ValueError(f"Avviso assente dall'eseguibile: {expected.name}")

    source_zip = args.exe.with_name(f"{args.exe.stem}-source.zip")
    with ZipFile(source_zip, "w", compression=ZIP_DEFLATED) as source_archive:
        for name, path in source_paths.items():
            source_archive.write(path, name)
        source_archive.writestr("licenses/THIRD_PARTY_NOTICES.txt", notices)

    dependency_zip = args.exe.with_name(f"{args.exe.stem}-dependency-sources.zip")
    if args.dependency_sources:
        write_dependency_sources(
            args.dependency_sources,
            args.source / "packaging" / "windows-dependency-sources.json",
            dependency_zip,
        )

    natives = [
        {
            "path": name.replace("\\", "/"),
            "sha256": hashlib.sha256(archive.extract(name)).hexdigest(),
        }
        for name in sorted(archive.toc)
        if Path(name).suffix.lower() in {".dll", ".pyd", ".exe"}
    ]
    inventory = {
        "format": 1,
        "target": "windows-amd64",
        "python": platform.python_version(),
        "artifact": {**describe(args.exe), "authenticode": args.authenticode},
        "application_source": describe(source_zip),
        "dependency_sources": describe(dependency_zip)
        if args.dependency_sources
        else None,
        "locked_wheels": dependencies,
        "source_files": {name: sha256(path) for name, path in source_paths.items()},
        "native_files": natives,
    }
    args.exe.with_suffix(".exe.inventory.json").write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
