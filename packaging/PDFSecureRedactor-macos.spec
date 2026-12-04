# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from runpy import run_path

from PyInstaller.utils.hooks import collect_dynamic_libs

root = Path(SPECPATH).parent
work = Path(workpath).parent
a = Analysis(
    [str(root / "pdf_secure_redactor" / "__main__.py")],
    pathex=[str(root)],
    binaries=collect_dynamic_libs("pymupdf") + collect_dynamic_libs("pikepdf"),
    datas=[
        (str(root / "pdf_secure_redactor" / "assets" / "icon.png"), "pdf_secure_redactor/assets"),
        (str(root / "LICENSE"), "pdf_secure_redactor"),
        (str(work / "THIRD_PARTY_NOTICES.txt"), "pdf_secure_redactor"),
    ],
    hiddenimports=["PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "PIL.ImageCms", "lxml.etree"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="PDFSecureRedactor",
    console=False, target_arch="arm64", upx=False,
)
collection = COLLECT(exe, a.binaries, a.datas, name="PDFSecureRedactor", upx=False)
app = BUNDLE(
    collection, name="PDF Secure Redactor.app",
    icon=str(work / "PDFSecureRedactor.icns"),
    bundle_identifier="org.pdfsecureredactor.desktop",
    version=run_path(str(root / "pdf_secure_redactor" / "__init__.py"))["__version__"],
)
