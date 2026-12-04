"""Windows file-type association for saved work sessions (.psrproj).

Everything is written under HKEY_CURRENT_USER, so no administrator rights are
needed and nothing is changed for other accounts. The ``UserChoice`` key that
records the user's default application is only ever read: Windows protects it
with a per-user hash and writing it directly is both unsupported and a way to
override the user's own decision. Making the app the default therefore ends in
a Windows chooser, where the user confirms.

A registration is only as good as the paths inside it. Both the command and
the icon are recorded as absolute paths, and either can rot: the application
is rebuilt somewhere else, the folder is renamed, a one-file build registers
something that lived in its own unpacking directory. Windows keeps treating
such an entry as valid - the file still looks associated, and nothing opens -
so the state has to be judged on whether those paths still lead anywhere,
not merely on whether the registry has something written in it.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
from enum import Enum
from pathlib import Path

LOGGER = logging.getLogger(__name__)

PROJECT_EXTENSION = ".psrproj"
PROG_ID = "PDFSecureRedactor.psrproj.1"
FRIENDLY_TYPE_NAME = "PDF Secure Redactor work session"
APPLICATION_NAME = "PDF Secure Redactor"

_CLASSES_ROOT = r"Software\Classes"
_USER_CHOICE_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts"
    rf"\{PROJECT_EXTENSION}\UserChoice"
)
_DEFAULT_APPS_URI = "ms-settings:defaultapps"


class AssociationState(Enum):
    """How the current user's system treats ``.psrproj`` files."""

    UNSUPPORTED = "unsupported"
    NOT_REGISTERED = "not_registered"
    #: Registered, but pointing at a file that is no longer there.
    STALE = "stale"
    REGISTERED_NOT_DEFAULT = "registered_not_default"
    DEFAULT = "default"

    @property
    def is_default(self) -> bool:
        return self is AssociationState.DEFAULT

    @property
    def needs_action(self) -> bool:
        """True when the user can still improve the association."""

        return self in {
            AssociationState.NOT_REGISTERED,
            AssociationState.STALE,
            AssociationState.REGISTERED_NOT_DEFAULT,
        }

    @property
    def is_broken(self) -> bool:
        """True when double-clicking a file cannot possibly work."""

        return self in {AssociationState.NOT_REGISTERED, AssociationState.STALE}


def is_supported() -> bool:
    return sys.platform == "win32"


def command_target(command: str | None) -> Path | None:
    """Return the program a registered shell command would actually run.

    The commands written here always quote the path, which is what makes it
    safe to pull back out: a bare split on spaces would break on every
    ``Program Files``.
    """

    text = str(command or "").strip()
    if not text:
        return None
    if text.startswith('"'):
        closing = text.find('"', 1)
        if closing <= 1:
            return None
        return Path(text[1:closing])
    head = text.split(" ", 1)[0]
    return Path(head) if head else None


def classify_state(
    registered_command: str | None,
    user_choice: str | None,
    *,
    prog_id: str = PROG_ID,
    targets_exist: bool = True,
) -> AssociationState:
    """Derive the association state from the registry facts that matter.

    Kept free of registry access so the decision table can be tested directly.
    ``targets_exist`` reports whether the paths inside the registration still
    lead somewhere; when they do not, being the user's default is worth
    nothing, because nothing will open.
    """

    if not registered_command:
        return AssociationState.NOT_REGISTERED
    if not targets_exist:
        return AssociationState.STALE
    if user_choice and user_choice.strip().casefold() == prog_id.casefold():
        return AssociationState.DEFAULT
    return AssociationState.REGISTERED_NOT_DEFAULT


def launch_command(executable: Path | str | None = None) -> str:
    """Return the shell command Windows should run for a double-clicked file."""

    if executable is not None:
        return f'"{Path(executable)}" "%1"'
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable)}" "%1"'
    interpreter = Path(sys.executable)
    windowed = interpreter.with_name("pythonw.exe")
    if windowed.is_file():
        interpreter = windowed
    return f'"{interpreter}" -m pdf_secure_redactor "%1"'


def icon_reference(executable: Path | str | None = None) -> str:
    """Return the icon Explorer should draw for ``.psrproj`` files.

    A one-file build unpacks itself into a temporary directory that is wiped
    the moment the application exits, so the bundled ``icon.ico`` sitting
    next to this module is only real while the process lives. Registering
    that path leaves Explorer pointing at nothing: the file type keeps the
    name but loses the icon, and the association looks like an impostor.
    The executable is used instead - PyInstaller embeds the icon into it -
    and only a genuine source checkout falls back to the asset on disk.
    """

    if executable is not None:
        return f'"{Path(executable)}",0'
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable)}",0'
    icon = Path(__file__).resolve().parent.parent / "assets" / "icon.ico"
    if icon.is_file() and not _is_inside_bundle(icon):
        return f'"{icon}",0'
    return ""


def _is_inside_bundle(path: Path) -> bool:
    """True when a path lives in the throwaway unpacking directory."""

    bundle = getattr(sys, "_MEIPASS", None)
    if not bundle:
        return False
    try:
        path.resolve().relative_to(Path(bundle).resolve())
    except (ValueError, OSError):
        return False
    return True


def read_registered_command() -> str | None:
    """Return the command registered for our ProgID, or None when absent."""

    if not is_supported():
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            rf"{_CLASSES_ROOT}\{PROG_ID}\shell\open\command",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "")
    except OSError:
        return None
    text = str(value).strip()
    return text or None


def read_user_choice() -> str | None:
    """Read (never write) the ProgID Windows currently treats as the default."""

    if not is_supported():
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _USER_CHOICE_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "ProgId")
    except OSError:
        return None
    text = str(value).strip()
    return text or None


def read_registered_icon() -> str | None:
    """Return the icon reference recorded for our ProgID, or None."""

    if not is_supported():
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            rf"{_CLASSES_ROOT}\{PROG_ID}\DefaultIcon",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "")
    except OSError:
        return None
    text = str(value).strip()
    return text or None


def _icon_target(icon: str | None) -> Path | None:
    """Strip the trailing index from ``"C:\\app.exe",0``."""

    text = str(icon or "").strip()
    if not text:
        return None
    if text.startswith('"'):
        closing = text.find('"', 1)
        return Path(text[1:closing]) if closing > 1 else None
    return Path(text.rsplit(",", 1)[0]) if "," in text else Path(text)


def registration_targets_exist(
    command: str | None,
    icon: str | None = None,
) -> bool:
    """True when everything the registration points at is still there."""

    program = command_target(command)
    if program is None or not program.is_file():
        return False
    picture = _icon_target(icon)
    if picture is not None and not picture.is_file():
        return False
    return True


def current_state() -> AssociationState:
    """Inspect the registry and report how ``.psrproj`` files are handled."""

    if not is_supported():
        return AssociationState.UNSUPPORTED
    try:
        command = read_registered_command()
        return classify_state(
            command,
            read_user_choice(),
            targets_exist=registration_targets_exist(
                command,
                read_registered_icon(),
            ),
        )
    except OSError:
        LOGGER.exception("Lettura dello stato di associazione non riuscita")
        return AssociationState.NOT_REGISTERED


def register_association(executable: Path | str | None = None) -> bool:
    """Register the ProgID and the extension for the current user only.

    Returns True when the registry now describes this application. The
    ``UserChoice`` key is deliberately left untouched.
    """

    if not is_supported():
        return False
    import winreg

    command = launch_command(executable)
    icon = icon_reference(executable)
    try:
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER, rf"{_CLASSES_ROOT}\{PROG_ID}"
        ) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, FRIENDLY_TYPE_NAME)
            winreg.SetValueEx(
                key, "FriendlyTypeName", 0, winreg.REG_SZ, FRIENDLY_TYPE_NAME
            )
        if icon:
            with winreg.CreateKey(
                winreg.HKEY_CURRENT_USER,
                rf"{_CLASSES_ROOT}\{PROG_ID}\DefaultIcon",
            ) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, icon)
        else:
            # Leaving a previous, now dead, icon behind would keep Explorer
            # drawing a blank where the application should be.
            try:
                winreg.DeleteKey(
                    winreg.HKEY_CURRENT_USER,
                    rf"{_CLASSES_ROOT}\{PROG_ID}\DefaultIcon",
                )
            except OSError:
                pass
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            rf"{_CLASSES_ROOT}\{PROG_ID}\shell\open",
        ) as key:
            winreg.SetValueEx(
                key, "FriendlyAppName", 0, winreg.REG_SZ, APPLICATION_NAME
            )
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            rf"{_CLASSES_ROOT}\{PROG_ID}\shell\open\command",
        ) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            rf"{_CLASSES_ROOT}\{PROJECT_EXTENSION}",
        ) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, PROG_ID)
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            rf"{_CLASSES_ROOT}\{PROJECT_EXTENSION}\OpenWithProgids",
        ) as key:
            winreg.SetValueEx(key, PROG_ID, 0, winreg.REG_NONE, b"")
    except OSError:
        LOGGER.exception("Registrazione dell'associazione .psrproj non riuscita")
        return False
    _refresh_shell()
    return True


def _refresh_shell() -> None:
    """Ask Explorer to pick up the new association without a logout."""

    if not is_supported():
        return
    try:
        import ctypes

        # SHCNE_ASSOCCHANGED with SHCNF_IDLIST
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
    except (OSError, AttributeError, ValueError):
        LOGGER.debug("Notifica di aggiornamento a Explorer non riuscita")


def open_default_apps_settings() -> bool:
    """Open the Windows panel where the user confirms the default app."""

    if not is_supported():
        return False
    try:
        subprocess.run(
            ["cmd", "/c", "start", "", _DEFAULT_APPS_URI],
            check=True,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        LOGGER.exception("Apertura delle impostazioni predefinite non riuscita")
        return False
    return True


def _open_with_dialog(sample: Path) -> bool:
    """Show the Windows chooser for one file, with its "always" tick box.

    This is the only supported way to reach the exact question that needs
    answering - which application should own ``.psrproj`` - instead of
    dropping the user on the general Default apps page to go looking for it.
    Windows still writes ``UserChoice`` itself, from the user's own answer.
    """

    import ctypes
    from ctypes import wintypes

    class _OpenAsInfo(ctypes.Structure):
        _fields_ = [
            ("pcszFile", wintypes.LPCWSTR),
            ("pcszClass", wintypes.LPCWSTR),
            ("oaifInFlags", wintypes.DWORD),
        ]

    # Show the chooser even though a default already exists, register the
    # extension for the account, and do not run anything afterwards: the
    # point is the association, not opening a throwaway file.
    flags = 0x00000010 | 0x00000001  # OAIF_EXEC is deliberately absent
    info = _OpenAsInfo(str(sample), None, flags)
    result = ctypes.windll.shell32.SHOpenWithDialog(None, ctypes.byref(info))
    # S_OK, or the user closing the dialog without choosing.
    return result in (0, 0x800704C7)


def prompt_default_application(sample: Path | str | None = None) -> str:
    """Ask Windows to let the user make this application the default.

    Returns which route was taken - ``"chooser"``, ``"settings"`` or
    ``"none"`` - so the caller can word what to expect next.
    """

    if not is_supported():
        return "none"
    temporary: Path | None = None
    try:
        target = Path(sample) if sample is not None else None
        if target is None or not target.is_file():
            handle, name = tempfile.mkstemp(
                prefix="associazione-", suffix=PROJECT_EXTENSION
            )
            with open(handle, "w", encoding="utf-8") as stream:
                stream.write("{}")
            temporary = Path(name)
            target = temporary
        if _open_with_dialog(target):
            return "chooser"
    except (OSError, AttributeError, ValueError):
        LOGGER.exception("Finestra di scelta dell'applicazione non disponibile")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return "settings" if open_default_apps_settings() else "none"
