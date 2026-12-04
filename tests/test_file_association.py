from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pdf_secure_redactor.core import file_association as fa
from pdf_secure_redactor.core.file_association import AssociationState


@pytest.mark.parametrize(
    ("command", "user_choice", "expected"),
    [
        (None, None, AssociationState.NOT_REGISTERED),
        ("", "PDFSecureRedactor.psrproj.1", AssociationState.NOT_REGISTERED),
        ('"app.exe" "%1"', None, AssociationState.REGISTERED_NOT_DEFAULT),
        ('"app.exe" "%1"', "", AssociationState.REGISTERED_NOT_DEFAULT),
        (
            '"app.exe" "%1"',
            "AcroExch.Document.DC",
            AssociationState.REGISTERED_NOT_DEFAULT,
        ),
        (
            '"app.exe" "%1"',
            "PDFSecureRedactor.psrproj.1",
            AssociationState.DEFAULT,
        ),
    ],
)
def test_state_classification_matches_the_specification(
    command: str | None,
    user_choice: str | None,
    expected: AssociationState,
) -> None:
    assert fa.classify_state(command, user_choice) is expected


def test_user_choice_comparison_ignores_case_and_padding() -> None:
    assert (
        fa.classify_state('"app.exe" "%1"', "  pdfsecureredactor.PSRPROJ.1 ")
        is AssociationState.DEFAULT
    )


def test_a_registration_pointing_nowhere_is_not_a_working_default() -> None:
    """Being the user's default is worth nothing if nothing opens.

    A rebuilt or renamed application leaves the registry describing a file
    that is gone. Windows keeps reporting the association as ours, so the
    only way to notice is to check that the paths still lead somewhere.
    """

    assert (
        fa.classify_state(
            '"C:\\gone\\app.exe" "%1"',
            fa.PROG_ID,
            targets_exist=False,
        )
        is AssociationState.STALE
    )
    assert AssociationState.STALE.needs_action
    assert AssociationState.STALE.is_broken
    assert not AssociationState.STALE.is_default
    assert not AssociationState.REGISTERED_NOT_DEFAULT.is_broken


def test_command_target_survives_a_path_with_spaces() -> None:
    assert fa.command_target('"C:\\Program Files\\App\\a.exe" "%1"') == Path(
        "C:\\Program Files\\App\\a.exe"
    )
    assert fa.command_target("C:\\App\\a.exe %1") == Path("C:\\App\\a.exe")
    assert fa.command_target("") is None
    assert fa.command_target(None) is None


def test_registration_targets_check_both_program_and_icon(
    tmp_path: Path,
) -> None:
    program = tmp_path / "app.exe"
    program.write_bytes(b"MZ")
    icon = tmp_path / "app.ico"
    icon.write_bytes(b"\x00")

    assert fa.registration_targets_exist(f'"{program}" "%1"', f'"{icon}",0')
    assert fa.registration_targets_exist(f'"{program}" "%1"', None)
    assert not fa.registration_targets_exist(f'"{program}" "%1"', '"C:\\no.ico",0')
    assert not fa.registration_targets_exist('"C:\\no.exe" "%1"', f'"{icon}",0')


def test_a_frozen_build_never_registers_its_unpacking_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The one-file bundle is deleted on exit; its icon cannot be registered.

    Pointing Explorer at the unpacked copy leaves the file type named after
    the application but drawn with no icon of its own - the association looks
    like an impostor of the program it actually is.
    """

    bundle = tmp_path / "_MEI123456"
    (bundle / "pdf_secure_redactor" / "assets").mkdir(parents=True)
    unpacked_icon = bundle / "pdf_secure_redactor" / "assets" / "icon.ico"
    unpacked_icon.write_bytes(b"\x00")
    executable = tmp_path / "PDFSecureRedactor.exe"
    executable.write_bytes(b"MZ")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))

    reference = fa.icon_reference()

    assert str(bundle) not in reference
    assert reference == f'"{executable}",0'
    # An explicit executable wins, so a repair registers what it repairs.
    assert fa.icon_reference(r"C:\Apps\other.exe") == r'"C:\Apps\other.exe",0'
    # And the guard itself recognises anything living inside the bundle.
    assert fa._is_inside_bundle(unpacked_icon)
    assert not fa._is_inside_bundle(executable)


def test_state_flags_describe_what_the_banner_should_do() -> None:
    assert AssociationState.DEFAULT.is_default
    assert not AssociationState.DEFAULT.needs_action
    assert AssociationState.NOT_REGISTERED.needs_action
    assert AssociationState.REGISTERED_NOT_DEFAULT.needs_action
    assert not AssociationState.UNSUPPORTED.needs_action
    assert not AssociationState.UNSUPPORTED.is_default


def test_launch_command_quotes_the_path_and_passes_the_file() -> None:
    command = fa.launch_command(Path(r"C:\Program Files\App\tool.exe"))
    assert command == r'"C:\Program Files\App\tool.exe" "%1"'


def test_launch_command_for_a_frozen_build_targets_the_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\PDFSecureRedactor.exe")

    assert fa.launch_command() == r'"C:\Apps\PDFSecureRedactor.exe" "%1"'


def test_launch_command_from_source_runs_the_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Python\python.exe")

    command = fa.launch_command()

    assert command.endswith('-m pdf_secure_redactor "%1"')
    assert "python" in command


def test_reads_return_nothing_on_unsupported_platforms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fa, "is_supported", lambda: False)

    assert fa.read_registered_command() is None
    assert fa.read_user_choice() is None
    assert fa.current_state() is AssociationState.UNSUPPORTED
    assert fa.register_association() is False
    assert fa.open_default_apps_settings() is False


def test_current_state_survives_a_registry_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fa, "is_supported", lambda: True)

    def explode() -> str:
        raise OSError("registro non disponibile")

    monkeypatch.setattr(fa, "read_registered_command", explode)

    assert fa.current_state() is AssociationState.NOT_REGISTERED


@pytest.mark.skipif(sys.platform != "win32", reason="registro solo su Windows")
def test_reading_the_real_registry_never_raises() -> None:
    """The startup check must never be able to crash the application."""

    assert fa.current_state() in set(AssociationState)


def test_user_choice_key_is_only_ever_read() -> None:
    """Windows protects UserChoice with a hash; we must never write to it."""

    import ast

    module = ast.parse(
        Path(fa.__file__).read_text(encoding="utf-8"),
        filename=fa.__file__,
    )
    writers = {"SetValueEx", "SetValue", "CreateKey", "DeleteKey", "DeleteValue"}
    offenders: list[str] = []
    for function in ast.walk(module):
        if not isinstance(function, ast.FunctionDef):
            continue
        touches_user_choice = any(
            isinstance(node, ast.Name) and node.id == "_USER_CHOICE_KEY"
            for node in ast.walk(function)
        )
        if not touches_user_choice:
            continue
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in writers
            ):
                offenders.append(f"{function.name} -> {node.func.attr}")
    assert not offenders, f"scrittura vietata su UserChoice: {offenders}"
