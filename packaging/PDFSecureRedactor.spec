# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-file recipe for the Windows desktop application."""

from importlib.util import find_spec
from pathlib import Path
from runpy import run_path

from PyInstaller.utils.hooks import collect_all, copy_metadata
from PyInstaller.utils.win32 import versioninfo


PROJECT_ROOT = Path(SPECPATH).resolve().parent
ENTRY_POINT = PROJECT_ROOT / "pdf_secure_redactor" / "__main__.py"
APP_ICON = PROJECT_ROOT / "packaging" / "icon.ico"
APP_VERSION = run_path(str(PROJECT_ROOT / "pdf_secure_redactor" / "__init__.py"))["__version__"]
COPYRIGHT = run_path(str(PROJECT_ROOT / "pdf_secure_redactor" / "core" / "app_info.py"))["COPYRIGHT"]
version_parts = tuple(int(part) for part in APP_VERSION.split("."))
if len(version_parts) != 3 or any(not 0 <= part <= 65535 for part in version_parts):
    raise ValueError(f"Expected a Windows-compatible major.minor.patch version: {APP_VERSION}")
file_version = (*version_parts, 0)
file_version_text = ".".join(map(str, file_version))
version_resource = versioninfo.VSVersionInfo(
    ffi=versioninfo.FixedFileInfo(filevers=file_version, prodvers=file_version, fileType=1),
    kids=[
        versioninfo.StringFileInfo([
            versioninfo.StringTable("040904B0", [
                versioninfo.StringStruct("FileDescription", "PDF Secure Redactor"),
                versioninfo.StringStruct("FileVersion", file_version_text),
                versioninfo.StringStruct("ProductName", "PDF Secure Redactor"),
                versioninfo.StringStruct("ProductVersion", APP_VERSION),
                versioninfo.StringStruct("OriginalFilename", "PDFSecureRedactor.exe"),
                versioninfo.StringStruct("LegalCopyright", COPYRIGHT),
            ]),
        ]),
        versioninfo.VarFileInfo([versioninfo.VarStruct("Translation", [0x0409, 1200])]),
    ],
)

# The .ico ships beside the .png so the registered .psrproj file type can point
# Explorer at a real icon file even in a one-file build.
datas = [
    (str(asset), "pdf_secure_redactor/assets")
    for asset in sorted(
        (PROJECT_ROOT / "pdf_secure_redactor" / "assets").glob("icon.*")
    )
]
datas.append((str(PROJECT_ROOT / "LICENSE"), "pdf_secure_redactor"))
notices = Path(workpath) / "THIRD_PARTY_NOTICES.txt"
run_path(str(PROJECT_ROOT / "scripts" / "windows_notices.py"))["write_notices"](PROJECT_ROOT, notices)
datas.append((str(notices), "pdf_secure_redactor"))
binaries = []
hiddenimports = [
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
]


def add_package(package):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas.extend(package_datas)
    binaries.extend(package_binaries)
    hiddenimports.extend(package_hiddenimports)


for package_name in ("fitz", "pymupdf", "pikepdf", "PIL"):
    add_package(package_name)

for distribution_name in ("PyMuPDF", "pikepdf", "Pillow", "PySide6-Essentials"):
    try:
        datas.extend(copy_metadata(distribution_name))
    except Exception:
        # Metadata is useful for version discovery but is not required by all
        # supported wheel revisions.
        pass

# pikepdf wheels use delvewheel and load qpdf from a sibling pikepdf.libs
# directory. Explicitly preserve that layout instead of relying only on PE
# dependency discovery, which may flatten the DLL into the extraction root.
pikepdf_module = find_spec("pikepdf")
if pikepdf_module is None or pikepdf_module.origin is None:
    raise RuntimeError("pikepdf is not installed in the build environment")
pikepdf_libs = Path(pikepdf_module.origin).resolve().parent.parent / "pikepdf.libs"
qpdf_dlls = sorted(pikepdf_libs.glob("qpdf*.dll"))
if not qpdf_dlls:
    raise RuntimeError(f"qpdf DLL not found under {pikepdf_libs}")
for library in sorted(pikepdf_libs.glob("*.dll")):
    binaries.append((str(library), "pikepdf.libs"))

# Preserve the native MuPDF DLL beside its extension module. The normal
# PyInstaller hook also discovers it; the explicit entry protects against
# changes in wheel dependency metadata.
pymupdf_module = find_spec("pymupdf")
if pymupdf_module is None or pymupdf_module.origin is None:
    raise RuntimeError("PyMuPDF is not installed in the build environment")
pymupdf_dir = Path(pymupdf_module.origin).resolve().parent
for library in sorted(pymupdf_dir.glob("*.dll")):
    binaries.append((str(library), "pymupdf"))


def deduplicate(entries):
    unique = []
    seen = set()
    for source, destination in entries:
        key = (str(Path(source).resolve()), destination)
        if key not in seen:
            seen.add(key)
            unique.append((source, destination))
    return unique


datas = deduplicate(datas)
binaries = deduplicate(binaries)
hiddenimports = sorted(set(hiddenimports))

# The application only ever imports QtCore, QtGui and QtWidgets, so the QML,
# Quick, 3D, multimedia, networking and PDF stacks that collect_all drags in
# are dead weight. Excluding the Python modules also stops PyInstaller from
# pulling the matching Qt DLLs.
EXCLUDED_MODULES = [
    # pikepdf uses lxml.etree for XMP, which is still bundled by its hook.
    "lxml.objectify",
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNetwork",
    "PySide6.QtNfc",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtSql",
    "PySide6.QtStateMachine",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
    # Development-only and unused standard library corners.
    "tkinter",
    "unittest",
    "doctest",
    "pydoc",
    "pdb",
    "lib2to3",
    "distutils",
    "setuptools",
    "pip",
    "pytest",
    "reportlab",
]

# Anything matched here is dropped from the archive after the analysis. The
# reason is recorded next to each rule because "why is this safe to remove?"
# is the question a future maintainer will ask.
DROPPED_BINARIES = {
    # Mesa software OpenGL, 20 MB. The UI is a raster QGraphicsView and never
    # creates an OpenGL context.
    "pyside6/opengl32sw.dll",
    # The whole QML/Quick runtime: unused, only QtWidgets is imported.
    "pyside6/qt6quick.dll",
    "pyside6/qt6qml.dll",
    "pyside6/qt6qmlmodels.dll",
    "pyside6/qt6qmlmeta.dll",
    "pyside6/qt6qmlworkerscript.dll",
    # Qt's own PDF engine; this application renders through PyMuPDF.
    "pyside6/qt6pdf.dll",
    # No networking, therefore no TLS backend either.
    "pyside6/qt6network.dll",
    "pyside6/plugins/tls/qopensslbackend.dll",
    "pyside6/plugins/tls/qcertonlybackend.dll",
    "pyside6/plugins/tls/qschannelbackend.dll",
    "pyside6/qt6opengl.dll",
    "pyside6/qt6virtualkeyboard.dll",
    # AVIF decoding, 8 MB. Imported pictures are re-encoded to PNG and the
    # file picker never offers .avif.
    "pil/_avif.cp312-win_amd64.pyd",
    # OpenSSL resolved from an unrelated program on PATH (a PostgreSQL
    # install). Python ships its own libcrypto-3.dll for hashlib, which is
    # what the application actually links against.
    "libcrypto-3-x64.dll",
    "libssl-3-x64.dll",
}


def _keep_binary(entry):
    name = entry[0].replace("\\", "/").lower()
    if name in DROPPED_BINARIES:
        return False
    # Qt ships translations for its own dialogs; this application carries its
    # own catalogue and never installs a QTranslator.
    if name.startswith("pyside6/translations/"):
        return False
    return True


def _keep_data(entry):
    name = entry[0].replace("\\", "/").lower()
    # Headers and the static import library are build-time artefacts of the
    # PyMuPDF wheel and cannot be used at runtime.
    if "mupdf-devel/" in name:
        return False
    if name.startswith("pyside6/translations/"):
        return False
    return True


a = Analysis(
    [str(ENTRY_POINT)],
    pathex=[str(PROJECT_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDED_MODULES,
    noarchive=False,
    optimize=1,
)

a.binaries = [entry for entry in a.binaries if _keep_binary(entry)]
a.datas = [entry for entry in a.datas if _keep_data(entry)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="PDFSecureRedactor",
    version=version_resource,
    icon=[str(APP_ICON)],
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
