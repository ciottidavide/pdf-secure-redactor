"""The handful of settings worth remembering between sessions.

Everything here is convenience, never correctness: a wiped or unreadable
store must leave the application fully usable, so every accessor answers
with a sensible default rather than raising.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QSettings

from pdf_secure_redactor.i18n import LANGUAGES

LOGGER = logging.getLogger(__name__)


class Preferences:
    """Typed access to the persisted user settings.

    The application deals in documents that are confidential by definition,
    so the recent list is opt-in and erasable: see ``remember_recent`` and
    ``clear_recent``.
    """

    #: Longer than this and the menu stops being a shortcut and becomes a
    #: list to read.
    MAX_RECENT = 8

    _LANGUAGE = "ui/language"
    _RECENT = "ui/recentFiles"
    _REMEMBER_RECENT = "ui/rememberRecent"
    _GEOMETRY = "ui/windowGeometry"
    _PANEL_PAGES = "ui/panelPages"
    _PANEL_SUMMARY = "ui/panelSummary"
    _CONTINUOUS_SCROLL = "ui/continuousScroll"

    def __init__(self, settings: QSettings | None = None) -> None:
        self._settings = settings if settings is not None else QSettings()
        if not self.remember_recent() and self._settings.contains(self._RECENT):
            self.clear_recent()

    # -- language ---------------------------------------------------------

    def language(self) -> str | None:
        """Return the stored language, or None when it is unset or unknown."""

        value = self._settings.value(self._LANGUAGE)
        code = str(value) if value else ""
        return code if code in LANGUAGES else None

    def set_language(self, code: str) -> None:
        if code in LANGUAGES:
            self._settings.setValue(self._LANGUAGE, code)

    # -- recent documents -------------------------------------------------

    def remember_recent(self) -> bool:
        value = self._settings.value(self._REMEMBER_RECENT, False)
        if isinstance(value, str):
            # An INI store round-trips booleans as text.
            return value.lower() in {"true", "1"}
        return bool(value)

    def set_remember_recent(self, enabled: bool) -> None:
        """Turn the history on or off, erasing it when it is turned off."""

        self._settings.setValue(self._REMEMBER_RECENT, bool(enabled))
        if not enabled:
            self.clear_recent()

    def recent_files(self) -> list[Path]:
        """Return the stored paths, most recent first.

        Paths that do not resolve right now are still returned: a document on
        a network share that happens to be offline should not quietly vanish
        from the user's history.
        """

        if not self.remember_recent():
            return []
        value = self._settings.value(self._RECENT, [])
        if isinstance(value, str):
            # A single stored entry comes back as a bare string.
            entries = [value] if value else []
        elif value is None:
            entries = []
        else:
            entries = [str(item) for item in value]
        return [Path(entry) for entry in entries if entry]

    def push_recent(self, path: Path | str) -> None:
        """Put a document at the top of the list, without duplicating it."""

        if not self.remember_recent():
            return
        target = Path(path)
        entries = [item for item in self.recent_files() if item != target]
        entries.insert(0, target)
        self._settings.setValue(
            self._RECENT,
            [str(item) for item in entries[: self.MAX_RECENT]],
        )

    def clear_recent(self) -> None:
        self._settings.remove(self._RECENT)

    # -- window layout ----------------------------------------------------

    def window_geometry(self) -> bytes | None:
        value = self._settings.value(self._GEOMETRY)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        return None

    def set_window_geometry(self, data: bytes) -> None:
        self._settings.setValue(self._GEOMETRY, bytes(data))

    def panel_visible(self, name: str) -> bool:
        key = self._PANEL_PAGES if name == "pages" else self._PANEL_SUMMARY
        value = self._settings.value(key, True)
        if isinstance(value, str):
            return value.lower() not in {"false", "0", ""}
        return bool(value)

    def set_panel_visible(self, name: str, visible: bool) -> None:
        key = self._PANEL_PAGES if name == "pages" else self._PANEL_SUMMARY
        self._settings.setValue(key, bool(visible))

    # -- reading mode -----------------------------------------------------

    def continuous_scroll(self) -> bool:
        """Whether the preview stacks the pages. Off unless stored otherwise.

        The default matters: single-page reading costs one rasterised page,
        so an unreadable store must never silently turn the column on.
        """

        value = self._settings.value(self._CONTINUOUS_SCROLL, False)
        if isinstance(value, str):
            return value.lower() in {"true", "1"}
        return bool(value)

    def set_continuous_scroll(self, enabled: bool) -> None:
        self._settings.setValue(self._CONTINUOUS_SCROLL, bool(enabled))

    def sync(self) -> None:
        """Flush to disk, tolerating a store that cannot be written."""

        try:
            self._settings.sync()
        except OSError:  # pragma: no cover - platform dependent
            LOGGER.warning("Impostazioni non salvate", exc_info=True)
