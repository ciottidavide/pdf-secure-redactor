from __future__ import annotations

import re
from pathlib import Path

import pytest

from pdf_secure_redactor import i18n

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_UI_SOURCES = (
    "pdf_secure_redactor/ui/main_window.py",
    "pdf_secure_redactor/ui/widgets.py",
    "pdf_secure_redactor/ui/preview.py",
)
# Words that would betray a hardcoded Italian string in user-visible text.
_ITALIAN_MARKERS = re.compile(
    r"\b(pagina|pagine|casella|caselle|omissis|documento|salvataggio|"
    r"trascina|elimina|impostazioni|verifica|elaborazione|annulla|"
    r"selezionare|attendere)\b",
    re.IGNORECASE,
)


@pytest.fixture(autouse=True)
def _restore_language():
    previous = i18n.get_language()
    yield
    i18n.set_language(previous)


def test_every_language_defines_the_same_keys() -> None:
    reference = set(i18n._IT)
    for code in i18n.LANGUAGES:
        catalogue = set(i18n._TRANSLATIONS[code])
        assert catalogue == reference, f"chiavi divergenti per '{code}'"


def test_placeholders_match_across_languages() -> None:
    for key, italian in i18n._IT.items():
        expected = set(_PLACEHOLDER.findall(italian))
        for code in i18n.LANGUAGES:
            translated = i18n._TRANSLATIONS[code][key]
            assert set(_PLACEHOLDER.findall(translated)) == expected, (
                f"segnaposto diversi per '{key}' in '{code}'"
            )


def test_non_italian_catalogues_are_actually_translated() -> None:
    """Guard against copy-pasted Italian left behind in another language."""

    for code in ("en", "es", "fr", "de"):
        catalogue = i18n._TRANSLATIONS[code]
        identical = [
            key
            for key, value in catalogue.items()
            if value == i18n._IT[key] and len(value) > 12
        ]
        # Short shared tokens (OK, AUTO, PDF filters) may legitimately match.
        assert not identical, f"testi non tradotti in '{code}': {identical}"


def test_tr_falls_back_to_italian_for_unknown_language() -> None:
    i18n.set_language("xx")
    assert i18n.get_language() == "it"
    assert i18n.tr("ready") == i18n._IT["ready"]


def test_tr_survives_missing_placeholder_values() -> None:
    i18n.set_language("it")
    assert "{" in i18n.tr("page")  # unformatted, but no exception
    assert i18n.tr("page", number=3) == "Pagina 3"


def test_ui_modules_do_not_hardcode_italian_user_text() -> None:
    """Every user-visible literal must come from the catalogue."""

    offenders: list[str] = []
    for relative in _UI_SOURCES:
        path = Path(relative)
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            stripped = line.strip()
            if (
                stripped.startswith("#")
                or stripped.startswith('"""')
                # Log records and window titles stay in the source language.
                or "LOGGER." in line
                or "logger." in line
            ):
                continue
            for literal in re.findall(r'"([^"\\]{14,})"', line):
                if _ITALIAN_MARKERS.search(literal):
                    offenders.append(f"{relative}:{number}: {literal[:60]}")
    assert not offenders, "stringhe italiane fisse nell'interfaccia:\n" + "\n".join(
        offenders
    )
