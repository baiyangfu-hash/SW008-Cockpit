"""A private lock held by one open cockpit window; the OS releases it on process exit."""
from __future__ import annotations

import errno
import os
import re
import stat
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path


def _window_path(directory: Path, token: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("无法识别工作室窗口登记。")
    return require_safe_workspace_path(
        directory.anchor, directory / "studio-windows" / (token + ".lock"), label="工作室窗口登记",
    )


def _lock(handle: BinaryIO, *, probe: bool = False) -> bool:
    # Probes take shared locks. Two concurrent readers of a crashed window
    # cannot make each other appear to be its owner.
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        lock = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
        lock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                         wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped)]
        lock.restype = wintypes.BOOL
        flags = 1 if probe else 3  # FAIL_IMMEDIATELY, plus EXCLUSIVE_LOCK for the window
        if lock(msvcrt.get_osfhandle(handle.fileno()), flags, 0, 1, 0, ctypes.byref(Overlapped())):
            return True
        code = ctypes.get_last_error()
        if code == 33:  # ERROR_LOCK_VIOLATION
            return False
        raise ctypes.WinError(code)

    import fcntl

    try:
        mode = fcntl.LOCK_SH if probe else fcntl.LOCK_EX
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def window_session_alive(slot: Path, token: str) -> bool:
    """Read the OS lock for the recorded window. Missing or released means closed."""
    path = _window_path(slot, token)
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size != 1:
            raise ValueError("工作室窗口登记文件损坏。")
        with path.open("rb") as handle:
            return not _lock(handle, probe=True)
    except FileNotFoundError:
        return False


class StudioWindowSession:
    def __init__(self, slot: Path) -> None:
        self.token = uuid4().hex
        self._path = _window_path(slot, self.token)
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._handle = self._path.open("x+b")
        try:
            self._handle.write(b"1")
            self._handle.flush()
            if not _lock(self._handle):
                raise RuntimeError("无法占用本窗口的工作室登记。")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()
            try:
                self._path.unlink(missing_ok=True)
            except PermissionError as error:
                if getattr(error, "winerror", None) != 32:
                    raise
                # A status reader still has the file open. The OS lock has already gone.
