from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from pdf_secure_redactor import tempfiles


def test_cleanup_retries_transient_file_lock(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    workspace = tempfiles.create_private_temp_directory(
        prefix="cleanup-",
        parent=tmp_path,
    )
    (workspace / "sensitive.bin").write_bytes(b"temporary")
    real_rmtree = tempfiles.shutil.rmtree
    attempts = 0

    def flaky_rmtree(path: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("transient lock")
        real_rmtree(path)

    monkeypatch.setattr(tempfiles.shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(tempfiles.time, "sleep", lambda _delay: None)

    tempfiles.cleanup_private_directory(workspace)

    assert attempts == 3
    assert not workspace.exists()


def test_startup_reaps_only_marked_workspaces_from_ended_processes(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    monkeypatch.setattr(tempfiles.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    active = tempfiles.create_private_temp_directory(prefix="pdf-secure-redactor-test-")
    unmarked = active.parent / "pdf-secure-redactor-unmarked"
    unmarked.mkdir()
    unmarked_file = unmarked / "document.pdf"
    unmarked_file.touch()
    create = """
import sys
from pathlib import Path
from pdf_secure_redactor.tempfiles import create_private_temp_directory
Path.home = classmethod(lambda cls: Path(sys.argv[1]))
path = create_private_temp_directory(prefix='pdf-secure-redactor-terminated-', parent=sys.argv[1], recoverable=True)
(path / 'document.pdf').write_bytes(b'temporary')
print(path)
"""
    ended = Path(
        subprocess.check_output(
            [sys.executable, "-c", create, str(tmp_path)], text=True
        ).strip()
    )
    try:
        assert tempfiles.reap_abandoned_workspaces() == 1
        assert not ended.exists()
        assert active.is_dir()
        assert unmarked_file.is_file()
    finally:
        tempfiles.cleanup_private_directory(active)
