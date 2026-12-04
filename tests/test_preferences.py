from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings

from pdf_secure_redactor.ui.preferences import Preferences


@pytest.fixture()
def preferences(tmp_path: Path) -> Preferences:
    """A store of its own, so the user's real settings are never touched."""

    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    preferences = Preferences(settings)
    preferences.set_remember_recent(True)
    return preferences


def test_recents_are_opt_in_and_old_implicit_history_is_erased(tmp_path: Path) -> None:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.setValue("ui/recentFiles", ["precedente.pdf"])

    preferences = Preferences(settings)
    preferences.push_recent(Path("riservato.pdf"))

    assert not preferences.remember_recent()
    assert not settings.contains("ui/recentFiles")


def test_language_round_trips(preferences: Preferences) -> None:
    assert preferences.language() is None
    preferences.set_language("de")
    assert preferences.language() == "de"


def test_unknown_language_is_refused(preferences: Preferences) -> None:
    preferences.set_language("de")
    preferences.set_language("klingon")
    assert preferences.language() == "de"


def test_recent_files_are_most_recent_first(preferences: Preferences) -> None:
    preferences.push_recent(Path("a.pdf"))
    preferences.push_recent(Path("b.pdf"))
    assert [item.name for item in preferences.recent_files()] == [
        "b.pdf",
        "a.pdf",
    ]


def test_recent_files_are_not_duplicated(preferences: Preferences) -> None:
    preferences.push_recent(Path("a.pdf"))
    preferences.push_recent(Path("b.pdf"))
    preferences.push_recent(Path("a.pdf"))
    names = [item.name for item in preferences.recent_files()]
    assert names == ["a.pdf", "b.pdf"]


def test_recent_files_are_capped(preferences: Preferences) -> None:
    for index in range(Preferences.MAX_RECENT + 4):
        preferences.push_recent(Path(f"doc-{index}.pdf"))
    entries = preferences.recent_files()
    assert len(entries) == Preferences.MAX_RECENT
    assert entries[0].name == f"doc-{Preferences.MAX_RECENT + 3}.pdf"
    assert all(item.name != "doc-0.pdf" for item in entries)


def test_a_single_recent_entry_survives_the_round_trip(
    preferences: Preferences,
) -> None:
    """A one-item list comes back from an INI store as a bare string."""

    preferences.push_recent(Path("only.pdf"))
    preferences.sync()
    assert [item.name for item in preferences.recent_files()] == ["only.pdf"]


def test_missing_files_stay_in_the_history(preferences: Preferences) -> None:
    """An offline network share must not silently empty the menu."""

    preferences.push_recent(Path("//server/share/absent.pdf"))
    assert len(preferences.recent_files()) == 1


def test_clearing_the_history_empties_it(preferences: Preferences) -> None:
    preferences.push_recent(Path("a.pdf"))
    preferences.clear_recent()
    assert preferences.recent_files() == []


def test_disabling_the_history_erases_and_stops_recording(
    preferences: Preferences,
) -> None:
    preferences.push_recent(Path("secret-case.pdf"))
    preferences.set_remember_recent(False)
    assert preferences.recent_files() == []

    preferences.push_recent(Path("another.pdf"))
    assert preferences.recent_files() == []

    preferences.set_remember_recent(True)
    assert preferences.recent_files() == []


def test_remember_recent_survives_an_ini_round_trip(tmp_path: Path) -> None:
    path = str(tmp_path / "settings.ini")
    first = Preferences(QSettings(path, QSettings.Format.IniFormat))
    first.set_remember_recent(False)
    first.sync()

    second = Preferences(QSettings(path, QSettings.Format.IniFormat))
    assert second.remember_recent() is False


def test_geometry_round_trips(tmp_path: Path) -> None:
    path = str(tmp_path / "settings.ini")
    first = Preferences(QSettings(path, QSettings.Format.IniFormat))
    assert first.window_geometry() is None
    first.set_window_geometry(b"\x01\x02\x03")
    first.sync()

    second = Preferences(QSettings(path, QSettings.Format.IniFormat))
    assert second.window_geometry() == b"\x01\x02\x03"


def test_panel_visibility_defaults_to_shown(preferences: Preferences) -> None:
    assert preferences.panel_visible("pages") is True
    assert preferences.panel_visible("summary") is True
    preferences.set_panel_visible("pages", False)
    assert preferences.panel_visible("pages") is False
    assert preferences.panel_visible("summary") is True
