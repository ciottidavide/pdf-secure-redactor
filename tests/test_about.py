from __future__ import annotations

from pathlib import Path
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from pdf_secure_redactor.core import app_info
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.ui.widgets import AboutDialog, LicenseDialog


def test_about_displays_project_author_as_plain_text(tmp_path: Path) -> None:
    application = QApplication.instance() or QApplication([])
    dialog = AboutDialog(tmp_path)
    label = dialog.findChild(QLabel, "aboutAuthor")
    assert app_info.author_name() == "Davide Ciotti"
    assert label.text() == tr("about_author", author="Davide Ciotti")
    assert label.textFormat() == Qt.TextFormat.PlainText
    dialog.close()
    application.processEvents()


def test_about_opens_the_full_license_with_copy_and_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    about = AboutDialog(tmp_path)
    expected = (
        Path(__file__)
        .resolve()
        .parents[1]
        .joinpath("LICENSE")
        .read_text(encoding="utf-8")
    )
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in expected
    opened = []

    def exercise(dialog: LicenseDialog) -> int:
        opened.append(dialog)
        dialog.resize(450, 200)
        dialog.show()
        application.processEvents()
        assert dialog.viewer.toPlainText() == expected
        assert dialog.viewer.isReadOnly()
        assert dialog.viewer.verticalScrollBar().maximum() > 0
        dialog.viewer.selectAll()
        dialog.viewer.copy()
        assert application.clipboard().text() == expected
        QTest.keyClick(dialog.viewer, Qt.Key.Key_Escape)
        assert not dialog.isVisible()
        return dialog.result()

    monkeypatch.setattr(LicenseDialog, "exec", exercise)
    try:
        about.show()
        about.license_button.click()
        assert len(opened) == 1
        assert about.isVisible()
    finally:
        about.close()
        application.processEvents()


def test_about_displays_component_licenses_and_opens_notices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    about = AboutDialog(tmp_path)
    rows = {
        row.text(0): (row.text(1), row.text(2))
        for index in range(about.components.topLevelItemCount())
        if (row := about.components.topLevelItem(index)) is not None
    }
    assert rows["PyMuPDF"][1] == "AGPL-3.0"
    assert rows["PySide6 Essentials"][1] == "LGPL-3.0"
    assert rows["Shiboken6"][1] == "LGPL-3.0"
    assert rows["pikepdf"][1] == "MPL-2.0"
    assert rows["qpdf"][1] == "Apache-2.0"
    assert rows["qpdf"][0] != tr("about_unavailable")
    assert rows["Pillow"][1] == "MIT-CMU"
    opened = []

    def exercise(dialog: LicenseDialog) -> int:
        opened.append(dialog.windowTitle())
        assert dialog.viewer.toPlainText() == app_info.third_party_notices()
        return dialog.result()

    monkeypatch.setattr(LicenseDialog, "exec", exercise)
    try:
        about.notices_button.click()
        assert opened == [tr("about_third_party")]
    finally:
        about.close()
        application.processEvents()
