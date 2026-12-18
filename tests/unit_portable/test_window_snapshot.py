"""Byte comparisons for the project-center tests with a live example window."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from auto_pm.infrastructure.studio_window import StudioWindowSession, window_session_alive


def window_snapshot(active: Path, owner: StudioWindowSession | None, *folders: Path) -> dict[Path, object]:
    def walk_error(error: OSError) -> None:
        raise error

    result: dict[Path, object] = {}
    slot = active / ".auto-pm"
    lock = slot / "studio-windows" / f"{owner.token}.lock" if owner is not None else None
    for folder in folders:
        for parent, dirs, files in os.walk(folder, onerror=walk_error):
            for name in dirs:
                result[Path(parent) / name] = None
            for name in files:
                path = Path(parent) / name
                if path == lock and owner is not None:
                    # Windows denies a second read of this exclusively locked byte.
                    # Compare the live owner and file identity, never skip sibling files.
                    assert owner._path == path and window_session_alive(slot, owner.token)
                    info = path.lstat()
                    assert os.path.samestat(info, os.fstat(owner._handle.fileno()))
                    result[path] = (owner, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                else:
                    result[path] = path.read_bytes()
    assert lock is None or isinstance(result.get(lock), tuple)
    return result


def test_only_the_live_window_lock_avoids_a_second_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    window = StudioWindowSession(tmp_path / ".auto-pm")
    try:
        sibling = window._path.with_name("other.lock")
        document = tmp_path / "status.txt"
        sibling.write_bytes(b"1")
        document.write_bytes(b"pending")
        blocked = {window._path}
        read = Path.read_bytes

        def checked_read(path: Path) -> bytes:
            if path in blocked:
                raise PermissionError("cannot read sample")
            return read(path)

        monkeypatch.setattr(Path, "read_bytes", checked_read)
        before = window_snapshot(tmp_path, window, tmp_path)
        assert before[sibling] == b"1" and before[document] == b"pending"
        assert window_snapshot(tmp_path, window, tmp_path) == before
        for other in (sibling, document):
            blocked.add(other)
            with pytest.raises(PermissionError, match="cannot read sample"):
                window_snapshot(tmp_path, window, tmp_path)
            blocked.remove(other)
    finally:
        window.close()
