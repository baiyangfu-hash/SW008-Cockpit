"""Inspect an explicitly selected, sealed backup in a new directory, without opening the original with SQLite."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import replace
from pathlib import Path

from auto_pm.infrastructure.continuity_backup import ContinuityBackupError, LedgerReport, verify_backup_file
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.control_root_guard import ControlRootGuardError, require_safe_workspace_path
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError, personal_data_directory


def _checked(path: Path) -> Path:
    if os.name == "nt" and path.drive.startswith("\\\\"):
        raise ContinuityBackupError("请选择本机磁盘上的路径。")
    absolute = path.absolute()
    return require_safe_workspace_path(Path(absolute.anchor), absolute, label="副本核验路径")


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _same_output(current: os.stat_result, created: os.stat_result, kind: int) -> bool:
    # Some filesystems return placeholder IDs. Equal placeholders cannot prove ownership.
    return (current.st_ino > 0 and current.st_dev > 0
            and stat.S_IFMT(current.st_mode) == stat.S_IFMT(created.st_mode) == kind
            and os.path.samestat(current, created))


class _UnknownOutput(ContinuityBackupError):
    """Keep the output for inspection when its identity cannot be established."""


def _require_output(path: Path, created: os.stat_result, kind: int) -> None:
    if not _same_output(_checked(path).lstat(), created, kind):
        raise _UnknownOutput(f"无法确认核验输出的身份，已停止操作并保留现场：{path}")


def _check_source(source: Path, original: os.stat_result) -> None:
    current = _checked(source).stat()
    if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1 or not current.st_ino:
        raise ContinuityBackupError("请选择单一普通文件，拒绝链接或无法识别身份的输入。")
    if _identity(current) != _identity(original):
        raise ContinuityBackupError("核验期间源文件发生变化。")
    if any(os.path.lexists(str(source) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ContinuityBackupError("源文件存在 SQLite 旁文件，请选择封存的单文件备份。")


def inspect_backup_copy(source: Path, target: Path, expected_sha256: str, *,
                        workspace: Path, control_root: Path) -> LedgerReport:
    """Return evidence for the new copy; the supplied digest binds bytes, never origin or recency."""
    if not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
        raise ContinuityBackupError("请提供所选备份的完整 SHA-256（64 位十六进制）。")
    try:
        source, target = _checked(source), _checked(target)
        if os.path.lexists(target):
            raise ContinuityBackupError("目标已存在，请指定全新的核验目录。")
        excluded = {personal_data_directory().resolve(), Path.home().resolve() / ".auto-pm"}
        for root in {control_root.resolve(), workspace.resolve()}:
            store = ContinuityStore(root)
            excluded.update((root, store.db_path.parent))
            if source == store.db_path:
                raise ContinuityBackupError("已选中活动账本，请指定封存的备份文件。")
        if any(target.is_relative_to(root) for root in excluded) or ".auto-pm" in (
            p.casefold() for p in target.parts
        ):
            raise ContinuityBackupError("核验目录须位于工程、控制根和驾驶舱数据区之外。")
        if source.name.casefold() == "continuity.db" and (
            source.parent.name.casefold() == ".auto-pm" or (source.parent / "workspace-identity.json").exists()
        ):
            raise ContinuityBackupError("已选中活动账本路径，请指定封存的备份文件。")
        original = source.stat()
        _check_source(source, original)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(source, flags), "rb") as reader:
            # On Windows 3.12 path stat and fstat may report different meanings
            # for ctime. Match object IDs across APIs, compare snapshots within each.
            opened = os.fstat(reader.fileno())
            if not os.path.samestat(opened, original) or not stat.S_ISREG(opened.st_mode):
                raise ContinuityBackupError("打开时源文件发生变化。")
            _check_source(source, original)
            header = reader.read(20)
            if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                raise ContinuityBackupError("需要封存的独立 SQLite 备份，文件头损坏或仍采用 WAL 格式。")
            reader.seek(0)
            target.mkdir(mode=0o700)
            directory = target.lstat()
            _require_output(target, directory, stat.S_IFDIR)
            staging = target / ".unverified.partial"
            copy = target / "verified-backup.db"
            # O_EXCL on both creations: never open an existing destination for writing.
            created = None
            try:
                with staging.open("xb") as writer:
                    created = os.fstat(writer.fileno())
                    _require_output(staging, created, stat.S_IFREG)
                    remaining = original.st_size
                    digest = hashlib.sha256()
                    while remaining:
                        block = reader.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ContinuityBackupError("复制期间源文件缩短。")
                        digest.update(block)
                        writer.write(block)
                        remaining -= len(block)
                    writer.flush()
                    os.fsync(writer.fileno())
                sealed = staging.lstat()
                _require_output(target, directory, stat.S_IFDIR)
                _require_output(staging, created, stat.S_IFREG)
                if reader.read(1) or digest.hexdigest() != expected_sha256.lower():
                    raise ContinuityBackupError("所选文件与给定 SHA-256 不符或复制期间发生变化。")
                _check_source(source, original)
                report = verify_backup_file(staging)
                if not report.ok:
                    raise ContinuityBackupError("副本核验未通过：" + "；".join(report.findings))
                if report.sha256 != digest.hexdigest():
                    raise ContinuityBackupError("复制后的副本摘要不符。")
                reader.seek(0)
                if hashlib.file_digest(reader, "sha256").hexdigest() != report.sha256:
                    raise ContinuityBackupError("复读源文件时摘要发生变化。")
                _check_source(source, original)
                if _identity(os.fstat(reader.fileno())) != _identity(opened):
                    raise ContinuityBackupError("核验期间已打开的源文件发生变化。")
                _require_output(target, directory, stat.S_IFDIR)
                _require_output(staging, created, stat.S_IFREG)
                if _identity(_checked(staging).lstat()) != _identity(sealed):
                    raise _UnknownOutput("核验副本元数据发生变化，已保留现场。")
                # Publish only checked bytes. link() refuses a concurrent destination;
                # an interrupted copy remains visibly unverified until this point.
                os.link(staging, copy)
                _require_output(target, directory, stat.S_IFDIR)
                _require_output(copy, created, stat.S_IFREG)
                _require_output(staging, created, stat.S_IFREG)
                staging.unlink()
                return replace(report, path=copy)
            except _UnknownOutput:
                raise
            except BaseException:
                # Never recursively clean a directory or unlink someone else's replacement.
                if target.exists():
                    _require_output(target, directory, stat.S_IFDIR)
                    if created is not None and os.path.lexists(staging):
                        _require_output(staging, created, stat.S_IFREG)
                        staging.unlink()
                    if not any(target.iterdir()):
                        _require_output(target, directory, stat.S_IFDIR)
                        target.rmdir()
                raise
    except (OSError, ControlRootGuardError, PersonalWorkspaceError) as error:
        raise ContinuityBackupError(f"无法在独立目录核验副本：{error}") from error
