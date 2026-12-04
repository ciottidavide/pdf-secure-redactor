# PDF Secure Redactor

A Python desktop application that turns a PDF with visual redaction marks into
a new document with the underlying content permanently removed.

[Run from source](#install-and-run-from-source) ·
[Build the Windows EXE](#standalone-windows-exe) ·
[Build the macOS DMG](#macos-dmg-for-apple-silicon) ·
[GitHub releases](#github-releases)

## Features

- Automatic detection of Redact annotations, opaque light or dark covers,
  vector rectangles, and possible raster bars.
- Page previews with editable areas, an **AUTO** badge, a high-visibility
  blue selection outline, and separate counts for automatic and manual areas.
- A fill colour for each redaction area, with white as the default.
- Movable, resizable, and rotatable text boxes and images. Imported images
  are stripped of EXIF metadata.
- Page reordering by dragging thumbnails or using buttons. Pages can be copied,
  pasted, duplicated, or deleted, and you can insert blank pages.
- Import selected pages from other PDFs and record where they came from.
- Save work in a `.psrproj` file and resume the session later.
- A menu bar with opt-in recent files, a shortcut reference based on the
  actual commands, and component version information.
- Undo and redo for page and preview edits, with menu labels that identify
  the operation.
- Language, window size, and panel visibility saved between sessions.
- Interface languages include Italian, English, Spanish, French, and German.
  Changes take effect immediately.
- Permanent PDF redactions using PyMuPDF.
- Full PDF rewrite and sanitization of JavaScript, attachments, actions,
  sensitive metadata, and layers.
- A 300 DPI RGB raster **PDF/A-2b** candidate on every export.
- **Maximum Security** mode with an additional flattening pass.
- A preflight check that runs the export checks and calculates the Security
  Score without keeping a PDF or report.
- Automatic post-processing checks and a Security Score from 0 to 100.
- On-demand JSON and text reports with a SHA-256 digest, plus rotating logs.

> Automatic detection can miss material. Always review the red areas in the
> preview before applying permanent redactions.

## Requirements

- Python 3.12 or later
- Windows, macOS, or Linux with a graphical desktop

## Install and run from source

Clone the repository using the URL under **Code** on GitHub. Open a terminal
in the project directory containing `pyproject.toml`.

### Windows

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pdf_secure_redactor
```

On Windows, you can also launch the app using
`.\.venv\Scripts\pdf-secure-redactor.exe`. Both commands use the local Python
environment. See [Standalone Windows EXE](#standalone-windows-exe) to build the
portable package.

### macOS and Linux

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m pdf_secure_redactor
```

## Using the application

On Windows, the application uses its own taskbar identity and icon, including
when launched through Python.

Drag a PDF or `.psrproj` file onto the opening area, or choose **Open PDF**.
Once a document is open, the preview replaces the opening area. Open another
document from the **File** menu, with `Ctrl+O`, or by dragging it into the window.

Review the highlighted redaction areas, make any edits, then run **Preflight
check**. It runs the redaction, PDF/A conversion, and verification pipeline
in a temporary workspace that is removed afterwards. The selected destination
receives no PDF or report from preflight. Review the score before choosing
**Export redacted PDF/A**. The app preserves the source PDF.

Change languages immediately from **View › Language**. The app remembers your
selection for the next launch.

### Menu bar

The menu bar, right-hand panel, and preview toolbar provide access to the
commands. The preview toolbar uses icons with tooltips. The menu and buttons
share command state, so they become unavailable together when a document is
required or processing is in progress.

| Menu | Commands |
| --- | --- |
| **File** | Open PDFs and projects, recent files, save projects, preflight, export PDF/A, close the document, quit |
| **Edit** | Undo and redo, copy, paste and duplicate pages, remove the selected object |
| **Pages** | Move pages, insert a blank page, import from another PDF, delete |
| **Tools** | Redaction areas, text editing, text boxes and images, Maximum Security, `.psrproj` association, log folder |
| **View** | Zoom, fit page, continuous scrolling, page navigation, panels, language |
| **Help** | Keyboard shortcuts, version and component information |

**Tools › Associate .psrproj files** remains available after you dismiss the
notification and becomes disabled once the association is set.
**Help › About PDF Secure Redactor** lists the component versions loaded at
runtime and their licences. It displays Davide Ciotti as the author.

Use **Read the licence** for the complete GNU AGPL v3 text, or **Third-party
licences** for the bundled components' notices. Both texts are available
offline in the portable build. You can scroll, copy, and close them with `Esc`.

**File › Save work** (`Ctrl+S`) saves the open project in place. **Save project
as…** always asks for a destination. **File › Close document** returns to the
opening view. If the project has unsaved changes, the app offers **Save**,
**Discard**, or **Cancel** before closing, quitting, or opening another PDF or
project. If saving fails or the new file cannot be opened, the current session
stays available.

**View › Continuous scrolling**, also available above the preview, switches
between two reading modes. With continuous scrolling off, the viewer shows a
single page. Scrolling past the bottom takes you to the top of the next page,
and scrolling backwards past the top takes you to the bottom of the previous
one. With continuous scrolling on, pages appear in a vertical column. Zoom
out to see neighbouring pages together. The selected thumbnail follows the
page occupying most of the viewport, and clicking a thumbnail navigates to
that page. Switching modes keeps the current page in view.

Continuous mode renders the visible pages and one neighbouring page on each
side, with up to two requests in flight. The remaining pages keep correctly
sized placeholders. This keeps the scrollbar stable and bounds rendering
memory as you move through a long document.

**View › Panels** hides the page strip or summary panel to give the preview
more room. The original proportions return when the panel reopens. The same
controls in the top-right header show whether each panel is visible.

The app remembers language, window size, panel visibility, and continuous
scrolling between sessions.

### Undo and redo

`Ctrl+Z` undoes an edit. `Ctrl+Y` or `Ctrl+Shift+Z` redoes it. The **Edit** menu
shows the affected action, for example **Undo Delete**.

You can undo moves, copies, pastes, duplicates, deletions, and page reordering,
as well as blank pages, imports, redaction areas, text boxes, images, and
changes to native page text. Rapid repeated arrow-key moves count as one
operation.

The open document has its own history of up to 50 operations. Closing or
replacing the document clears the history. Undo and redo are disabled during
processing, apply only to the editing session, and exclude PDF/A export and
sanitization. The history is kept in memory.

Undoing an import removes its pages from the page plan but keeps their bytes
in the temporary archive so redo is immediate. Saving compacts the archive
to the pages still in use.

### Recent files and privacy

**File › Recent files** lists up to eight documents and projects when
**Remember recent files** is enabled. The option starts off, and enabling it
stores the paths locally. **Clear history** empties the list. Turning the
option off also clears it immediately.

Unavailable files stay listed. This preserves entries on temporarily
disconnected network drives. Selecting an unavailable file displays a notice.

### Preview quality

MuPDF renders the page at the resolution needed for the current zoom. The app
requests a new render when the zoom gesture stops, then replaces the bitmap
while keeping objects fixed in PDF point coordinates.

Rendering is limited to 8 pixels per point (576 DPI) and 40 megapixels per
page. The cache holds up to 320 MB and evicts the least recently used
non-visible pages first. In a test on a 37-page A4 text document, both modes
stayed under the limit and memory usage remained stable when moving from page
5 to page 36.

Zooming back out also triggers a render at a lower resolution. This preserves
thin strokes that can disappear when Qt scales down a large bitmap.

### Editing text in continuous mode

Native text can be edited on any visible page in continuous mode. Double-click
the text on the page you want to edit, regardless of which thumbnail is
selected. Scrolling is paused while the inline editor remains anchored to the
page.

### Handling damaged documents

The app reads annotations individually and skips those the PDF engine cannot
load. The summary shows a notice per affected page and retains technical
details in the session summary when available.

The app skips hyperlink (`/Link`) entries silently during annotation reading.
Export still removes them along with other annotations.

### Redaction areas

The **AUTO** badge marks areas identified by automatic detection. You can move
and resize them like manual areas, and press `Delete` to remove the selected
area. Selection adds a blue outline and a badge. Eight white resize handles
keep their screen size across zoom levels and have hit targets larger than
the visible squares.

Click the swatch in the top-right corner of an area to choose its RGB fill
colour. White is the default to avoid using ink for the fill when printing.
The work file stores the colour for each area. The underlying content is
permanently removed regardless of fill colour.

### Context menus

Right-clicking selects the item under the pointer and opens the corresponding
menu.

- **Redaction area** — change its colour, apply that colour to all areas on
  the page, duplicate, or delete.
- **Image** — open options, restore the original proportions, reset rotation,
  copy, duplicate, paste, or delete.
- **Text box** — edit, toggle bold, italic, or underline, adjust size or
  colour, reset rotation, copy, duplicate, paste, or delete.
- **Empty page area** — paste at the clicked position or insert a redaction
  area, text box, or image.

Copy and paste work for text boxes and images within a session. The pasted
object is centred at the clicked position and can be edited independently.

### Text boxes and images

**Text box** (`Ctrl+Shift+T`) inserts formatted text with controls for font,
size, style, alignment, colours, background opacity, border, and rotation.
Double-click a box to reopen its options.

**Add image** (`Ctrl+Shift+I`) inserts an image you can move, resize, and
rotate. Corner handles preserve proportions by default. Hold `Shift` for
free resizing, or double-click to adjust opacity and rotation precisely.
Imported images are re-encoded and stripped of all EXIF metadata, such as GPS
coordinates and embedded thumbnails. The work file embeds the image so it
remains available if the original file is moved or removed.

Text boxes and images are drawn after redaction. If one overlaps a
redaction, the app asks for confirmation. The redaction removes the original
content and the added object remains visible above it.

### Results window

The results window shows the exported file, its destination, and buttons to
**Open PDF** or **Open destination**. It also shows the security checks and
the score.

After preflight or export, **Compare redactions** shows the source and PDF/A
result side by side for each confirmed area. The outline and surrounding
margin help you review what remains visible at the edges. These crops are
available in the results window only. For a plan without redactions, the
summary reports **No redactions requested** and marks the corresponding
checks as **Not applicable**.

**By default, export writes only the PDF/A.** The app displays the security
report on screen. Use **Generate log files** to write and open the
`.security-report.txt` and `.security-report.json` files. Reports include
the final PDF's SHA-256 digest, check results, and page provenance. They omit
metadata values, paths, source names, coordinates, and exception details.
Store `.psrproj` work files containing project data or imported pages with
the same care as the original documents.

### Saving and resuming work

**Save work** writes a `.psrproj` project with page order, automatic and manual
redaction areas and their colours, text boxes, images, language, and options.
The main source PDF stays separate. The project stores its path and SHA-256
digest. Pages imported from other PDFs are embedded in the work file.

Use **Resume work** or drag a `.psrproj` into the opening area to restore the
session. If the source PDF has moved, the app looks beside the project file
and then asks you to locate it. If the source was changed, the app blocks
resuming the project. Restore the original or open the changed PDF as a new
document and review the areas again. Preflight and export also require the
original source bytes. Export stops if a confirmed area cannot be applied.

#### Windows file association for .psrproj

At startup, the app checks how Windows opens `.psrproj` files. It shows a
banner only when the association needs attention.

| Detected state | Action shown |
| --- | --- |
| File type not registered | **Associate .psrproj files** |
| Registered with a different default app | **Open .psrproj files with this application** |
| Registered and already the default | Banner hidden |

Registration uses `HKEY_CURRENT_USER` and requires no administrator
privileges. Windows protects the `UserChoice` key that sets the default app.
PDF Secure Redactor reads that key, registers the file type, and opens Windows
Default Apps so you can confirm the choice. When you return, the app refreshes
the association status without restarting.

### Managing pages

The thumbnails show the final page order. Drag a thumbnail or use the move
buttons to reorder it. You can copy, paste, duplicate, or delete pages as
long as at least one remains. Insert a blank page after the selection when
needed. Redaction areas, text boxes, and images stay with their pages through
reordering, duplication, and copy and paste.

Numbers sit to the left of the thumbnails. The selected page has a blue border
and a bold number. An orange dot and tooltip identify blank, imported, or
copied pages. The icon buttons below the thumbnails appear in two rows.
Their tooltips, the **Pages** menu, and the right-click menu name each action.
`Ctrl+Z` undoes these operations.

### Importing pages from another PDF

Use the last button below the thumbnails or **Import pages** from the context
menu. Choose a PDF and select pages in the preview grid. The **Pages** field
accepts ranges such as `1-3, 7` and stays synchronized with the grid.
**Insert** lets you place pages after the current page, at the end, at the
start, or after a specified page. Imported pages stay selected and can be
moved by dragging or with `Alt+Up` and `Alt+Down`. Dropping another PDF onto
an open document prompts you to open it or import pages from it.

The import dialog summarizes the source PDF before insertion. Detected
sensitive areas come in as red areas to review. Removable annotations stay
with their pages, and active content is listed in the summary on the right.
Document-level items such as catalog JavaScript, attachments, and metadata
are excluded from the import.

The project embeds only the selected pages, so it can reopen even if the PDF
they came from has moved or been deleted. Projects with imports use a
single-file container. Projects without imports retain their existing format.
Pages removed from the plan are excluded when saving.

The manifest records the original file name, SHA-256 digest, and page
number. The report lists each final page, its provenance type, and its source
page.

```
Page provenance
--------------------------------------------
Page 1: from page 1
Page 2: from page 2
Page 3: imported from page 2
```

The main PDF stays referenced by path and digest.

### Editing existing text

Double-click a native text line to edit it in place. **Edit text**
(`Ctrl+Shift+E`) keeps this mode active. Hovering outlines editable blocks and
one click opens the editor. Press `Enter` to apply the change or `Esc` to
cancel. An empty field removes the text. Re-entering the original text clears
the edit.

The replacement retains the original font, size, colour, and baseline when
space permits. Adjacent lines stay in place. If the new text is too long,
the app reduces the font size to fit and shows a notice in the status bar.

The app chooses a font in this order and reports its choice in the status bar.

1. The embedded font, if it contains all the characters needed.
2. The same font installed on the system, for example Arial, Times New Roman,
   or Calibri. Embedded subsets tend to contain only the original glyphs.
   Embedded CID fonts cannot be reused for new text in this workflow.
3. A substitute based on the original style, serifs, and spacing when the
   font family is unavailable.

The edit removes the original text from the page content. Removal is
clipped to the selected block to preserve nearby lines, table borders,
underlines, and the page background.

Rotated or vertical text and the invisible OCR layer of a scan are outside
the scope of inline editing. To edit text covered by a redaction selection,
remove or move the area first.

### Searching a PDF

**Find in PDF**, immediately left of the zoom controls, opens the search panel
at the top right of the preview. Use `Ctrl+F` to open it or `Esc` and **×**
to close it. The search covers words and phrases in the existing text of the
current page plan. The counter shows the current match, and the arrows
navigate between matches.

**Redact result** adds areas for the current match. **Redact all results**
adds them for every match in one undoable operation. Scans without a text
layer need OCR before their words can be searched.

### Keyboard shortcuts

**Help › Keyboard shortcuts** (`F1`) shows the current bindings.

| Command | Shortcut |
| --- | --- |
| Open PDF | `Ctrl+O` |
| Resume work from a `.psrproj` | `Ctrl+Shift+O` |
| Save the open project | `Ctrl+S` |
| Save project as | `Ctrl+Shift+S` |
| Close document | `Ctrl+W` |
| Preflight check | `F5` |
| Export redacted PDF/A | `Ctrl+E` |
| Find in PDF | `Ctrl+F` |
| Add redaction area | `Ctrl+Shift+A` |
| Edit text | `Ctrl+Shift+E` or double-click the text |
| Text box | `Ctrl+Shift+T` |
| Add image | `Ctrl+Shift+I` |
| Delete selected object | `Delete` |
| Move or resize selected area | Arrow keys or `Ctrl` + arrow keys |
| Zoom | `Ctrl++`, `Ctrl+-`, and `Ctrl+0` to fit |
| Scroll | Mouse wheel. At the bottom, continue to the next page |
| Previous or next page | `Page Up` or `Page Down` |
| Undo | `Ctrl+Z` |
| Redo | `Ctrl+Y` or `Ctrl+Shift+Z` |
| Copy, paste, or duplicate page | `Ctrl+C`, `Ctrl+V`, `Ctrl+D` |
| Move page up or down | `Alt+Up`, `Alt+Down` |
| Keyboard shortcuts | `F1` |
| Quit | `Ctrl+Q` |

While editing inline text, copy and paste keystrokes go to the text editor,
and page shortcuts are paused.

Rotating logs are stored in `%LOCALAPPDATA%\PDFSecureRedactor\logs` on
Windows and the user state directory on other platforms. Logs contain only
warnings and errors with the exception type. Variable arguments and
tracebacks are omitted. At startup, the app removes temporary workspaces
left by finished processes from its private area. Active processes lock a
marker file in their workspace. The app cleans up publication workspaces
on other volumes when the operation completes normally.

## Standalone Windows EXE

The launcher at `.venv\Scripts\pdf-secure-redactor.exe` runs from the local
Python environment. Use the build script from the project directory in
PowerShell to create the single-file portable EXE.

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1
```

The build requires Windows x64, **Python 3.12.10 x64**, and access to a package
index compatible with pip or a local directory of wheels. The script uses the
`py` launcher when available. Specify an interpreter with `-PythonExe`.

To prepare the wheel cache on a Windows x64 PC with access to the index:

```powershell
py -3.12 -m pip download --only-binary=:all: --require-hashes `
    -r .\packaging\requirements-windows.lock -d .\build\wheelhouse
```

The script installs offline from `build\wheelhouse` when that directory
exists. Use `-Wheelhouse` to point to a different directory containing the same
wheels. You can prepare the cache on another PC and copy it over.

1. The script creates a temporary virtual environment and installs the wheel
   versions pinned by SHA-256 in `packaging/requirements-windows.lock`.
2. It builds the `onefile` EXE, checks its native components, and runs the
   self-test.
3. It writes the EXE, checksum, inventory, and ZIP of the application source
   used for the build to `dist`. With a dependency source cache, it also
   creates a ZIP of those sources. The inventory includes SHA-256 digests
   and the Authenticode status.
4. It removes the temporary environment. If replacing files in `dist` fails,
   the script restores files already replaced and retains the backups if
   recovery is incomplete.

### Package contents

Windows Explorer shows the application version in **Properties → Details**.
Deployment scripts can read the four-part file version with PowerShell:

```powershell
[version](Get-Item -LiteralPath .\dist\PDFSecureRedactor.exe).VersionInfo.FileVersion
```

For application version `1.0.0`, the file version is `1.0.0.0` and the
product version is `1.0.0`.

The application depends on `PySide6-Essentials`, which includes Qt Core, Gui,
and Widgets. The build retains `lxml.etree` for XMP metadata and checks that
`lxml.objectify` is absent from the archive.

The spec excludes unused components, including the QML/Quick runtime, Qt's
PDF engine and networking and TLS components, Mesa software OpenGL, Pillow's
AVIF decoder, Qt's translation files, and development headers from the
PyMuPDF wheel. The application has its own translations. See
`packaging/PDFSecureRedactor.spec` for the rules and their rationale.

The build also filters out OpenSSL DLLs that PyInstaller might pick up from
unrelated programs on the `PATH`. Review the bundled libraries after a major
PySide6 or PyMuPDF update.

The self-test initializes Qt offscreen, checks PDF/A-2b conversion, and runs
a redacted export with before-and-after comparison on a synthetic PDF. To
repeat it manually:

```powershell
$test = Start-Process `
    -FilePath .\dist\PDFSecureRedactor.exe `
    -ArgumentList "--self-test" `
    -WindowStyle Hidden `
    -Wait `
    -PassThru
if ($test.ExitCode -ne 0) {
    throw "Self-test failed: $($test.ExitCode)"
}
```

Copy `PDFSecureRedactor.exe` to another 64-bit Windows 10 or 11 PC to run it
without a local Python installation. The first launch can take a few seconds
while the `onefile` package extracts its bundled components. Default local
builds produce an unsigned EXE.

For a signed release, use the thumbprint of a code-signing certificate whose
private key is available in your certificate store, and the URL of an RFC
3161 timestamp service. `-RequireSignature` requires a valid signature before
the build is published to `dist`. The script verifies Authenticode and hashes
the executable after signing.

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1 `
    -RequireSignature -SigningThumbprint $thumbprint -TimestampUrl $timestampUrl
```

To verify the build from the repository, use the following command and provide
a new evidence directory. To repeat the test on a clean Windows system, copy
the EXE, checksum, inventory, and `scripts/test_windows_release.ps1` to a VM
or Windows Sandbox and adjust the paths.

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\scripts\test_windows_release.ps1 `
    -Exe .\dist\PDFSecureRedactor.exe -EvidenceDirectory .\tmp\verifica-release
```

The script uses the native Windows Qt plugin, exports a synthetic PDF, and
records the SHA-256 digests of the EXE and PDF in `verifica.json`. Pass
`-VeraPdf` with the path to `verapdf.bat` to validate the export as PDF/A-2b.
Use `-RequireSignature` when checking a release that must be signed.

Build the Windows EXE on Windows. The
[PyInstaller documentation](https://pyinstaller.org/en/stable/usage.html)
explains the `onefile` format.

## macOS DMG for Apple Silicon

On an Apple Silicon Mac, open Terminal in the project directory and run the
build with native arm64 Python 3.12.10.

```sh
python3.12 scripts/build_macos.py
```

The script creates a temporary environment, builds a standalone app, and
produces a DMG. It mounts the DMG read-only to check the app bundle, run the
offscreen and native Cocoa self-tests, and export a synthetic PDF. The DMG,
test PDF, SHA-256 digests, wheel inventory, and application source ZIP go
into a build folder under `dist/`.

Use `--wheelhouse` for a local collection of macOS wheels and `--verapdf`
to supply the validator for PDF/A-2b validation. The test build uses
PyInstaller's ad hoc signing. For public distribution, prepare Developer ID
signing, notarization, and the corresponding sources for the libraries
bundled in the macOS build.

## GitHub releases

When a release is available, open **Releases**, choose a version, and download
the package for your platform. On Windows, run `PDFSecureRedactor.exe`. The
release assets include checksum information and the corresponding sources.

PDF Secure Redactor is licensed under the [GNU AGPL v3](LICENSE), version 3
only. **Read the licence** and **Third-party licences** in the About dialog
are available offline. The notices include upstream references and relevant
licence texts.

### Publishing the Windows release

The build script creates the EXE, checksum, inventory, and
`PDFSecureRedactor-source.zip` from the inputs used for the build. To include
dependency sources, download the archives listed in
`packaging/windows-dependency-sources.json` to a local directory using the
listed filenames. The script uses `build/release-sources` automatically if
present and verifies the hashes before creating the dependency source ZIP.

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1 `
    -DependencySources .\build\release-sources
```

Create a GitHub Release for the tag of the source used for the build and
attach these files from `dist/`.

- `PDFSecureRedactor.exe`
- `PDFSecureRedactor.exe.sha256.txt`
- `PDFSecureRedactor.exe.inventory.json`
- `PDFSecureRedactor-source.zip`
- `PDFSecureRedactor-dependency-sources.zip`

Keep source code, scripts, tests, build configuration, and licence texts in
Git. Keep `build/` and `dist/` local. The inventory ties the EXE to both
source archives by SHA-256. Make the corresponding sources for that exact
binary available from the same release, in line with
[GNU AGPL v3, section 6](https://www.gnu.org/licenses/agpl-3.0.html#section6).

### Rebuilding the Windows portable with modified Qt

The package includes Qt and Qt for Python. To rebuild with modified,
interface-compatible libraries, use the Qt Base, Qt SVG, and PySide/Shiboken
sources in the dependency archive. Follow the
[Qt for Python wheel build instructions](https://doc.qt.io/qtforpython-6/building_from_source/index.html)
on Windows x64 with Python 3.12.10 and your modified Qt libraries. Build
compatible PySide6 Essentials and Shiboken6 wheels together. From the root
of the application source archive, create a temporary environment as follows.

```powershell
py -3.12 -m venv .\build\venv-qt
$python = ".\build\venv-qt\Scripts\python.exe"
& $python -m pip install --require-hashes --only-binary=:all: -r .\packaging\requirements-windows.lock
$qtWheels = (Get-ChildItem .\build\wheel-qt-modificate -Filter *.whl).FullName
& $python -m pip install --no-deps --force-reinstall $qtWheels
& $python -I -m PyInstaller --clean --distpath .\dist\qt-modificato --workpath .\build\qt-modificato .\packaging\PDFSecureRedactor.spec
```

Place the two custom wheels in `build/wheel-qt-modificate`. Run the new EXE
from `dist/qt-modificato`. To test it, launch it with `Start-Process` and
`--self-test --self-test-native` and check for exit code zero. See the
[Qt LGPL v3 obligations](https://www.qt.io/development/open-source-lgpl-obligations)
and [third-party notices](THIRD_PARTY_NOTICES.txt).

## Project layout

- `pdf_secure_redactor/pdf/` — analysis, detection, redaction, and sanitization.
- `pdf_secure_redactor/pdf/pdfa.py` — PDF/A-2b reconstruction and checks.
- `pdf_secure_redactor/pdf/editor.py` — page plan, text boxes, images, and native
  text replacements.
- `pdf_secure_redactor/pdf/text_style.py` — font and style extraction and font
  selection for inline editing.
- `pdf_secure_redactor/pdf/importer.py` — archive of imported PDF pages and
  their provenance.
- `pdf_secure_redactor/core/` — orchestration, verification, scoring, reports,
  and logging.
- `pdf_secure_redactor/core/project.py` — `.psrproj` reader and writer.
- `pdf_secure_redactor/core/file_association.py` — Windows `.psrproj` association.
- `pdf_secure_redactor/i18n.py` — translations used at runtime.
- `pdf_secure_redactor/ui/` — PySide6 interface and editable preview.
- `pdf_secure_redactor/ui/preferences.py` — language, recent files, and window
  layout preferences.
- `pdf_secure_redactor/ui/history.py` — snapshot-based undo and redo.
- `pdf_secure_redactor/assets/` — application icon.
- `tests/` — synthetic cases with ordinary, hostile, scanned, and rotated PDF
  pages.

## Processing modes

### Normal

Applies permanent redactions and text replacements, rewrites and sanitizes
the document, then reconstructs the output as a 300 DPI RGB raster PDF/A-2b.
The resulting PDF has no selectable or searchable text.

### Maximum Security

Performs an additional 300 DPI raster flattening pass before sanitization
and final PDF/A reconstruction. This adds a defensive step for documents
with mixed content. The app enables this mode automatically when the source
contains optional layers.

### PDF/A-2b engine

Each export uses a conservative conversion. The conversion function can also
be used independently of the graphical interface.

```python
from pdf_secure_redactor.pdf import convert_to_pdfa_2b

result = convert_to_pdfa_2b(
    "documento-redatto.pdf",
    "documento-archivio.pdf",
    dpi=300,
)
assert result.validation.is_structurally_valid
```

Conversion rebuilds each page as an RGB image without transparency, removes
interactive structures, adds XMP metadata with PDF/A identification `2/B`
and an `OutputIntent` with an sRGB ICC profile, then rewrites the file as PDF
1.7. It publishes the file atomically after the internal checks pass.

`is_structurally_valid` indicates that the file belongs to the engine's raster
subset and passed fail-closed structural checks using pikepdf/qpdf and
PyMuPDF. The report records the profile, validator type, and SHA-256 digest
of the saved bytes.

For independent ISO 19005-2 validation, run [veraPDF](https://verapdf.org/)
on the exact bytes you intend to archive.

```powershell
verapdf -f 2b documento-archivio.pdf
```

Validate again after signing, OCR, or any other change to the file. veraPDF is
a separate tool.

The PDF/A engine was tested with veraPDF Greenfield 1.30.2. Both the synthetic
hostile document and the 14-page test PDF passed profile `2b`. For regulated
workflows, run an external validator on each file destined for archiving.

### Italian AGID guidelines

The application uses **PDF/A-2b (ISO 19005-2:2011)**, one of the formats
recommended in
[Annex 2 to the Italian AGID guidelines on electronic documents](https://www.agid.gov.it/sites/agid/files/2024-06/allegato_2_formati_di_file_e_riversamento.pdf).
Level `b` preserves the visual appearance of rasterized documents. The app
makes no claim about semantic structure or reading order.

PDF/A is a file-format requirement. Overall compliance with the
[AGID guidelines](https://www.agid.gov.it/sites/agid/files/2024-06/Linee_guida_sul_documento_informatico.pdf)
also depends on persistent identification, Annex 5 metadata, signatures,
accessibility, document management, and preservation. The system and
organization using the file remain responsible for these requirements.

## Security Score

Final checks look for issues including:

- recoverable target text;
- residual annotations, layers, JavaScript, or attachments;
- sensitive metadata and incremental revisions;
- missing or invalid PDF/A-2b identification, XMP, OutputIntent, or sRGB ICC
  profile;
- structural integrity and successful opening with two independent parsers.

The app publishes the PDF only with a score of at least **95/100** and all
critical checks passed. It keeps work files in a private temporary area.
When verification rejects a candidate, the app displays the outcome and
removes temporary files. Export errors preserve any existing destination
PDF.

To replace a destination file atomically, the app needs a private staging
area on the destination volume. It asks for another folder when that area
cannot be created.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
```

The tests create synthetic PDFs with covered text, layers, active content,
and edited page plans. They run redaction, conversion, and preflight checks,
then verify that target text is no longer extractable and that the expected
PDF/A structure is present.

To generate the visual comparison files:

```powershell
.\.venv\Scripts\python scripts\visual_qa.py --gui
```

## Security considerations

- Keep the original PDF in a protected location and share only the redacted
  copy with its intended recipients.
- Redacting a PDF invalidates existing digital signatures.
- The final PDF/A is rasterized. Accessibility, searchable text, and logical
  structure require a separate workflow and renewed PDF/A validation.
- Preflight uses temporary files during processing, then removes them. It
  leaves the selected destination free of preflight PDFs and reports.
- Work files (`.psrproj`) are unencrypted. They contain redaction coordinates,
  inserted images, and any imported pages. Protect them like the original PDFs.
- When enabled, recent files stores the names and paths of the last eight
  documents opened. On a shared computer, turn off **File › Recent files ›
  Remember recent files**, or use **Clear history** at the end of the session.
- The results include qpdf parsing, a MuPDF rendering sample, and geometry
  checks. Run end-to-end checks in your target readers on the exported PDF
  and record its SHA-256 digest.
