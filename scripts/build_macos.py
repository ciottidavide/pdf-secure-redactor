#!/usr/bin/env python3
"""Build and smoke-test a macOS Apple Silicon disk image."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NAME = "PDFSecureRedactor"
BUNDLE = "PDF Secure Redactor.app"


def run(*args: str | Path, cwd: Path) -> None:
    subprocess.run(args, cwd=cwd, check=True)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wheelhouse", type=Path, help="Install wheels from a local directory"
    )
    parser.add_argument(
        "--verapdf", type=Path, help="Validate the exported PDF with veraPDF"
    )
    args = parser.parse_args()
    if sys.platform != "darwin" or platform.machine() != "arm64":
        parser.error("Serve macOS con un interprete Apple Silicon (arm64).")
    if sys.version_info[:3] != (3, 12, 10):
        parser.error("Serve Python 3.12.10.")

    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".macos-", dir=dist) as temp:
        work = Path(temp)
        source = work / "source"
        source.mkdir()
        for name in (
            "LICENSE",
            "LICENSE-MIT.txt",
            "THIRD_PARTY_NOTICES.txt",
            "README.md",
            "pyproject.toml",
            "requirements.txt",
            ".env.example",
        ):
            shutil.copyfile(ROOT / name, source / name)
        for name in ("pdf_secure_redactor", "scripts", "packaging"):
            shutil.copytree(
                ROOT / name,
                source / name,
                ignore=shutil.ignore_patterns(
                    "__pycache__", "*.pyc", ".DS_Store", ".env"
                ),
            )

        env = work / "venv"
        venv.EnvBuilder(with_pip=True).create(env)
        python = env / "bin" / "python"
        publish = work / "publish"
        publish.mkdir()
        report = work / "pip-report.json"
        pip_args = [
            "--isolated",
            "install",
            "--only-binary=:all:",
            "--report",
            str(report),
        ]
        if args.wheelhouse:
            pip_args.extend(
                [
                    "--no-index",
                    "--find-links",
                    str(args.wheelhouse.resolve(strict=True)),
                ]
            )
        run(
            python,
            "-I",
            "-m",
            "pip",
            *pip_args,
            "-r",
            source / "packaging" / "requirements-macos-arm64.txt",
            cwd=source,
        )
        run(python, "-I", "-m", "pip", "check", cwd=source)
        wheels = json.loads(report.read_text(encoding="utf-8"))["install"]
        (publish / "dependencies.json").write_text(
            json.dumps(
                [
                    {
                        "name": item["metadata"]["name"],
                        "version": item["metadata"]["version"],
                        "hashes": item["download_info"]["archive_info"]["hashes"],
                    }
                    for item in wheels
                ],
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        spec_work = work / "pyinstaller"
        spec_work.mkdir()
        run(
            python,
            "-c",
            """
import sys
from pathlib import Path
from runpy import run_path
from PIL import Image

source, work = map(Path, sys.argv[1:])
with Image.open(source / "pdf_secure_redactor/assets/icon.png") as icon:
    icon.resize((1024, 1024)).save(work / "PDFSecureRedactor.icns")
summary = (source / "THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
summary = summary.split("The pikepdf wheel notices also identify", 1)[0]
summary += ("Obtain the corresponding application and dependency sources "
            "alongside the macOS binary from the same release.\n")
run_path(str(source / "scripts/windows_notices.py"))["write_notices"](
    source, work / "THIRD_PARTY_NOTICES.txt",
    python_license=source / "packaging/macos/Python-3.12.10.txt",
    introduction=summary,
)
""",
            source,
            spec_work,
            cwd=source,
        )
        run(
            python,
            "-I",
            "-m",
            "PyInstaller",
            "--workpath",
            spec_work,
            "--distpath",
            work / "bundle",
            source / "packaging" / "PDFSecureRedactor-macos.spec",
            cwd=source,
        )
        image_dir = work / "image"
        image_dir.mkdir()
        run("ditto", work / "bundle" / BUNDLE, image_dir / BUNDLE, cwd=work)
        (image_dir / "Applications").symlink_to("/Applications")
        dmg = publish / f"{NAME}-macOS-arm64.dmg"
        run(
            "hdiutil",
            "create",
            "-volname",
            "PDF Secure Redactor",
            "-srcfolder",
            image_dir,
            "-format",
            "UDZO",
            dmg,
            cwd=work,
        )

        mount = work / "mount"
        mount.mkdir()
        run(
            "hdiutil",
            "attach",
            "-readonly",
            "-nobrowse",
            "-mountpoint",
            mount,
            dmg,
            cwd=work,
        )
        export = publish / "self-test-export.pdf"
        try:
            executable = mount / BUNDLE / "Contents" / "MacOS" / NAME
            run("lipo", "-verify_arch", "arm64", executable, cwd=work)
            run("codesign", "--verify", "--deep", "--strict", mount / BUNDLE, cwd=work)
            run(executable, "--self-test", cwd=work)
            run(
                executable,
                "--self-test",
                "--self-test-native",
                "--self-test-export",
                export,
                cwd=work,
            )
        finally:
            run("hdiutil", "detach", mount, cwd=work)

        validation = "not_run"
        if args.verapdf:
            from xml.etree import ElementTree

            checksum = sha256(export)
            result = subprocess.check_output(
                [
                    args.verapdf.resolve(strict=True),
                    "-f",
                    "2b",
                    "--format",
                    "xml",
                    export,
                ],
                cwd=work,
            )
            if not any(
                node.get("isCompliant") == "true"
                for node in ElementTree.fromstring(result).iter("{*}validationReport")
            ) or checksum != sha256(export):
                raise RuntimeError("veraPDF non ha confermato il PDF/A-2b esportato.")
            validation = "compliant"
        shutil.make_archive(str(publish / f"{NAME}-source"), "zip", source)
        checksums = {path.name: sha256(path) for path in sorted(publish.iterdir())}
        (publish / "verification.json").write_text(
            json.dumps(
                {
                    "target": "macos-arm64",
                    "macos": platform.mac_ver()[0],
                    "qt_platform": "cocoa",
                    "self_test": "passed",
                    "verapdf": validation,
                    "sha256": checksums,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        output = dist / f"macos-arm64-{checksums[dmg.name][:12]}"
        publish.rename(output)
        print(output / dmg.name)


if __name__ == "__main__":
    main()
