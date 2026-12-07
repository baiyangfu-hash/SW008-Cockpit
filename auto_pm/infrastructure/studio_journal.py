"""A small independent SQLite journal and a cross-process barrier for studio mode changes."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.sqlite_compat import (
    STUDIO_FORMAT,
    mark_compatible_writer,
    require_writer,
)


class StudioStateError(RuntimeError):
    """A studio operation could not establish authority or safely access the operating state."""


def _checked_file(path: Path) -> None:
    require_safe_workspace_path(Path(path.anchor), path, label="工作室状态")
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise StudioStateError(f"工作室记录应是唯一链接的普通文件：{path.name}")


def _database(slot: Path, *, create: bool) -> Path | None:
    if os.name != "posix" or os.path.lexists(slot / "studio-state-established"):
        return _open_database_path(slot, create=create)

    # POSIX link() publishes without replacing anyone else's file. Until the initializer
    # unlinks its private staging name the database briefly has two links. Serialize this
    # markerless phase on the directory inode; established journals need no extra lock.
    import fcntl

    require_safe_workspace_path(Path(slot.anchor), slot, label="工作室状态目录")
    if create:
        slot.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if create:
            raise
        return None
    try:
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StudioStateError("工作室状态仍在初始化，请稍后重新打开。") from None
                time.sleep(0.01)
        if not os.path.samestat(os.fstat(descriptor), slot.lstat()):
            raise StudioStateError("工作室状态目录在初始化期间发生变化。")
        return _open_database_path(slot, create=create)
    finally:
        os.close(descriptor)


def _open_database_path(slot: Path, *, create: bool) -> Path | None:
    path = slot / "studio-state.sqlite"
    marker = slot / "studio-state-established"
    for file in (
        marker,
        path,
        *(Path(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")),
    ):
        _checked_file(file)
    if not path.exists():
        if marker.exists() and not path.exists():
            raise StudioStateError("原工作室状态记录缺失，请核对原工作区备份。")
        if not create:
            if not path.exists():
                return None
            _checked_file(path)
            return path
        slot.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=slot, prefix=".studio-") as staging:
            staged = Path(staging) / "journal"
            with closing(sqlite3.connect(staged)) as conn:
                conn.execute(f"PRAGMA application_id={STUDIO_FORMAT}")
                mark_compatible_writer(conn)
                conn.execute(
                    "CREATE TABLE events (number INTEGER PRIMARY KEY, record TEXT NOT NULL)"
                )
                conn.execute("CREATE TABLE identity (workspace TEXT NOT NULL)")
                conn.execute("INSERT INTO identity VALUES (?)", (os.path.normcase(str(slot)),))
                conn.commit()
            try:
                if os.name == "nt":
                    staged.rename(path)
                else:
                    os.link(staged, path)
                    staged.unlink()
            except FileExistsError:
                pass
        _checked_file(path)  # A competing publisher must satisfy the same file checks.
    if not marker.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as inspect:
            if create:
                require_writer(inspect, StudioStateError)
                if inspect.execute("PRAGMA application_id").fetchone()[0] not in (0, STUDIO_FORMAT):
                    raise StudioStateError("工作室记录格式无法识别，请保留原数据并改用兼容版本。")
            if inspect.execute("SELECT workspace FROM identity").fetchall() != [(os.path.normcase(str(slot)),)]:
                raise StudioStateError("工作室状态记录与当前工作区身份不符。")
            if inspect.execute("SELECT 1 FROM events LIMIT 1").fetchone() and not marker.exists():
                raise StudioStateError("已使用过的工作室缺少身份标记，请先核对原记录。")
        if create:
            try:
                marker.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                _checked_file(marker)
    return path


@contextmanager
def journal(slot: Path, *, write: bool = False, create: bool = True):
    """Readers hold a SHARED lock through a business action, transitions hold EXCLUSIVE through commit."""
    with _storage_errors():
        path = _database(slot, create=create)
        if path is None:
            yield None
            return
        uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
    try:
        with _storage_errors():
            conn.execute("BEGIN EXCLUSIVE" if write else "BEGIN")
            (format_id,) = conn.execute("PRAGMA application_id").fetchone()
            if format_id not in (0, STUDIO_FORMAT):
                raise StudioStateError("工作室记录格式无法识别，请保留原数据并改用兼容版本。")
            required = require_writer(conn, StudioStateError) if write or create else None
            if conn.execute("SELECT workspace FROM identity").fetchall() != [
                (os.path.normcase(str(slot)),)
            ]:
                raise StudioStateError("工作室状态记录与当前工作区身份不符。")
        yield conn
        with _storage_errors():
            if write and conn.total_changes:
                if format_id == 0:
                    conn.execute(f"PRAGMA application_id={STUDIO_FORMAT}")
                if required == 0:
                    mark_compatible_writer(conn)
            conn.commit()
    finally:
        conn.close()


@contextmanager
def _storage_errors():
    try:
        yield
    except (sqlite3.Error, OSError, ValueError, ControlRootGuardError) as error:
        raise StudioStateError(f"独立工作室记录不可用，操作已停止：{error}") from error


def initial() -> dict:
    return {"mode": "ACTIVE", "window_managed": False, "windows": [], "maintenance": None}


def records(conn: sqlite3.Connection | None, *, last: bool = False) -> list[dict]:
    if conn is None:
        return []
    with _storage_errors():
        order = "DESC LIMIT 1" if last else "ASC"
        items = [
            json.loads(row[0])
            for row in conn.execute(f"SELECT record FROM events ORDER BY number {order}")
        ]
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("state"), dict):
                raise StudioStateError("工作室状态记录损坏。")
            state = item["state"]
            if (
                state.get("mode") not in ("ACTIVE", "PAUSED", "MAINTENANCE")
                or type(state.get("window_managed")) is not bool
                or not isinstance(state.get("windows"), list)
                or any(not isinstance(token, str) for token in state["windows"])
                or (state["mode"] == "MAINTENANCE") != isinstance(state.get("maintenance"), dict)
            ):
                raise StudioStateError("工作室状态记录字段损坏。")
        return items


def append(conn: sqlite3.Connection, record: dict) -> None:
    with _storage_errors():
        conn.execute(
            "INSERT INTO events (record) VALUES (?)", (json.dumps(record, ensure_ascii=False),)
        )


def current_backup(slot: Path) -> str:
    path = slot / "studio-backup-current"
    with _storage_errors():
        _checked_file(path)
        try:
            with path.open("rb") as stream:
                value = stream.read(65)
        except FileNotFoundError:
            return ""
        return value.decode("ascii") if len(value) == 64 else ""


def set_current_backup(slot: Path, digest: str) -> None:
    """Called under the studio barrier; loss/partial write can only invalidate a backup."""
    path = slot / "studio-backup-current"
    if not digest and not os.path.lexists(path):
        return
    with _storage_errors():
        _checked_file(path)
        with path.open("wb") as stream:
            stream.write(digest.encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
