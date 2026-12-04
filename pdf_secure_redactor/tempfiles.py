"""Private temporary workspaces with verified, retrying cleanup."""

from __future__ import annotations

import atexit
import gc
import hashlib
import os
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_RETRY_DELAYS = (0.0, 0.05, 0.1, 0.2, 0.4, 0.8, 1.2, 1.5)
_LEASE_NAME = ".lease"
_LEASE_SIGNATURE = b"PDFSecureRedactor workspace v1"
_leases: dict[Path, BinaryIO] = {}


def _managed_root(parent: Path) -> Path:
    user = hashlib.sha256(os.fsencode(Path.home())).hexdigest()[:16]
    return parent / f".pdf-secure-redactor-workspaces-{user}"


def _is_local_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_file_attributes", 0)
        & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and (os.name == "nt" or info.st_uid == os.getuid())
    )


def _lock_lease(lease: BinaryIO) -> None:
    lease.seek(0)
    if os.name == "nt":
        msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def reap_abandoned_workspaces() -> int:
    """Remove marked workspaces whose process no longer holds the lease."""

    removed = 0
    for parent in {Path(tempfile.gettempdir()).resolve(), Path.home().resolve()}:
        root = _managed_root(parent)
        if not _is_local_directory(root):
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for directory in entries:
            marker = directory / _LEASE_NAME
            if not directory.name.startswith(
                "pdf-secure-redactor-"
            ) or not _is_local_directory(directory):
                continue
            try:
                info = marker.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size != len(
                    _LEASE_SIGNATURE
                ):
                    continue
                if (
                    getattr(info, "st_file_attributes", 0)
                    & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    continue
                with marker.open("r+b") as lease:
                    _lock_lease(lease)
                    if lease.read(len(_LEASE_SIGNATURE)) != _LEASE_SIGNATURE:
                        continue
                # Windows needs the marker closed before removing its directory.
                if _is_local_directory(directory):
                    shutil.rmtree(directory)
                    removed += 1
            except OSError:
                continue
    return removed


def create_private_temp_directory(
    *,
    prefix: str,
    parent: Path | str | None = None,
    recoverable: bool = False,
) -> Path:
    """Create an application-owned temporary directory."""

    recoverable = recoverable or (
        parent is None and prefix.startswith("pdf-secure-redactor-")
    )
    if not recoverable:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))

    root = _managed_root(Path(parent or tempfile.gettempdir()).resolve())
    root.mkdir(mode=0o700, exist_ok=True)
    if not _is_local_directory(root):
        raise OSError("Directory temporanea dell'applicazione non valida")
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    lease = None
    try:
        lease = (directory / _LEASE_NAME).open("x+b", buffering=0)
        _lock_lease(lease)
        lease.write(_LEASE_SIGNATURE)
        _leases[directory] = lease
    except OSError:
        if lease is not None:
            lease.close()
        _best_effort_cleanup(directory)
        raise
    return directory


def _best_effort_cleanup(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError:
        # Registered only as a final process-exit fallback.
        pass


def cleanup_private_directory(path: Path | str) -> None:
    """Remove a private workspace, retrying transient Windows file locks."""

    target = Path(path)
    lease = _leases.pop(target, None)
    if lease is not None:
        lease.close()
    last_error: OSError | None = None
    for delay in _RETRY_DELAYS:
        if delay:
            time.sleep(delay)
        gc.collect()
        try:
            shutil.rmtree(target)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            last_error = exc

    # Do not silently claim that a simulation retained no files. Keep a final
    # process-exit retry registered, then fail the current operation explicitly.
    atexit.register(_best_effort_cleanup, target)
    raise RuntimeError(
        "Impossibile eliminare in modo verificabile l'area temporanea "
        f"{target.name}; chiudere le applicazioni che la stanno usando e "
        "riprovare."
    ) from last_error


@contextmanager
def temporary_workspace(
    *,
    prefix: str,
    parent: Path | str | None = None,
) -> Iterator[Path]:
    """Yield a private workspace and verify its deletion before returning."""

    directory = create_private_temp_directory(prefix=prefix, parent=parent)
    try:
        yield directory
    finally:
        cleanup_private_directory(directory)
