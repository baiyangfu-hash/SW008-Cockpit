"""归档管理器

负责旧版交付物和交付物打包的归档操作：
- 将当前版本归档到 archive/ 子目录
- 生成 archive_info.md 归档说明
- 列出/恢复/清理归档版本
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from auto_pm.application.delivery.constants import (
    ARCHIVE_DIR_TEMPLATE,
    ARCHIVE_INFO_FILENAME,
    ARCHIVE_MANIFEST_FILENAME,
    DEFAULT_ARCHIVE_KEEP,
    DIR_ARCHIVE,
    DIR_DELIVERY,
    DIR_PACKAGE,
    MB,
)
from auto_pm.application.delivery.payload import BUILD_OUTPUTS, check_component, check_local
from auto_pm.infrastructure.control_root_guard import is_link_like
from auto_pm.infrastructure.studio_guard import studio_action, studio_write

_PACKAGE = re.compile(r".+_V[^/]+_\d{8}(?:~\d+)?\.zip\Z", re.IGNORECASE)



def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _managed_packages(archive: Path, *, recover_switch: bool = False) -> dict[str, str]:
    registry = check_local(archive / ".auto-pm-managed-packages.json")
    if not registry.exists():
        return {}
    record = json.loads(registry.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("schema") != "auto-pm.delivery.packages.v1"
            or not isinstance(record.get("sha256"), dict)):
        raise ValueError(f"交付包托管登记无法识别: {registry}")
    entries = record["sha256"]
    if not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) for value in entries.values()):
        raise ValueError(f"交付包托管摘要无法识别: {registry}")
    if "pending" in record:
        pending = record["pending"]
        if (not recover_switch or not isinstance(pending, dict)
                or not isinstance(pending.get("name"), str)
                or not isinstance(pending.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", pending["sha256"])):
            raise ValueError(f"无法识别待核对的交付包替换记录: {registry}")
        name = pending["name"]
        check_component(name)
        if not _PACKAGE.fullmatch(name):
            raise ValueError(f"无效的待核对 ZIP 名称: {name}")
        destination = check_local(archive / name)
        actual = _digest(destination) if destination.is_file() else None
        if actual == pending["sha256"]:
            entries[name] = actual  # The rename completed before the interruption.
        elif actual != entries.get(name) or actual is None:
            entries.pop(name, None)  # The name is absent or now holds unrelated content.
        _save_managed_packages(archive, entries)
    return entries


def _save_managed_packages(
    archive: Path, packages: dict[str, str], *, pending: dict[str, str] | None = None,
) -> None:
    registry = check_local(archive / ".auto-pm-managed-packages.json")
    record = {"schema": "auto-pm.delivery.packages.v1", "sha256": packages}
    if pending is not None:
        record["pending"] = pending
    with TemporaryDirectory(dir=archive) as temp:
        staged = Path(temp) / "index"
        staged.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        staged.replace(registry)


class ArchiveManager:
    """归档管理器 — 纯文件操作，无外部依赖"""

    def __init__(self, project_root: str | Path) -> None:
        self._project_root = Path(project_root)
        self._delivery_dir = self._project_root / DIR_DELIVERY
        self._package_dir = self._project_root / DIR_PACKAGE

    @contextmanager
    def mutation_lock(self) -> Iterator[None]:
        """Serialize mutations of the shared delivery folder; a process exit releases the lock."""
        with studio_write(self._project_root, "delivery", ValueError):
            check_local(self._delivery_dir).mkdir(parents=True, exist_ok=True)
            path = check_local(self._delivery_dir / ".delivery.lock")
            with path.open("a+b") as handle:
                handle.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as error:
                    raise ValueError("交付目录正在执行其他操作，请稍后重试") from error
                yield

    # ── 交付物归档 ──────────────────────────────────────

    @studio_action(lambda self: self._project_root, ValueError)
    def archive_delivery(
        self, old_version: str, new_version: str, summary: str = ""
    ) -> Path | None:
        """将当前 06_交付物/ 根目录内容归档到 archive/ 子目录。

        Args:
            old_version: 被归档的版本号（如 V1.0.0）
            new_version: 替代的新版本号（如 V1.0.1）
            summary: 变更摘要

        Returns:
            归档目标目录路径，如果无内容可归档则返回 None
        """
        check_component(old_version)
        if not check_local(self._delivery_dir).exists():
            return None
        items = [check_local(self._delivery_dir / name) for name in BUILD_OUTPUTS]
        items = [path for path in items if path.exists()]
        if not items:
            return None

        date_str = datetime.now().strftime("%Y%m%d")
        archive_dir_name = ARCHIVE_DIR_TEMPLATE.format(version=old_version, date=date_str)
        archive_dir = check_local(self._delivery_dir / DIR_ARCHIVE)
        archive_dir.mkdir(exist_ok=True)
        archive_dest = archive_dir / archive_dir_name
        suffix = 0
        while True:
            try:
                archive_dest.mkdir()
                break
            except FileExistsError:
                suffix += 1
                archive_dest = archive_dir / f"{archive_dir_name}~{suffix}"

        moved = []
        try:
            total_size = 0
            for item in items:
                dest = archive_dest / item.name
                item.replace(dest)
                moved.append(dest)
                total_size += self._dir_size(dest)
            self._write_archive_info(
                archive_dest / ARCHIVE_INFO_FILENAME,
                version=old_version, size_bytes=total_size, summary=summary, replaced_by=new_version,
            )
        except OSError:
            for saved in reversed(moved):
                saved.replace(self._delivery_dir / saved.name)
            (archive_dest / ARCHIVE_INFO_FILENAME).unlink(missing_ok=True)
            archive_dest.rmdir()
            raise

        return Path(archive_dest)

    @studio_action(lambda self: self._project_root, ValueError)
    def archive_package(
        self, old_version: str, new_version: str, summary: str = "", *,
        package_path: Path | None = None, retain_source: bool = False,
    ) -> Path | None:
        """Reserve an unused archive name before copying; retain the old live ZIP until publication."""
        if not check_local(self._package_dir).is_dir():
            return None
        candidates = self.package_paths() if package_path is None else [package_path]
        if not candidates:
            return None
        source = candidates[0]
        if source.parent != self._package_dir or not _PACKAGE.fullmatch(source.name):
            raise ValueError(f"无法识别交付包: {source}")
        check_local(source)
        archive_dir = check_local(self._package_dir / DIR_ARCHIVE)
        archive_dir.mkdir(exist_ok=True)
        manifest = check_local(archive_dir / ARCHIVE_MANIFEST_FILENAME)
        owned = _managed_packages(archive_dir)
        dest = archive_dir / source.name
        suffix = 0
        while True:
            try:
                output = dest.open("xb")
                break
            except FileExistsError:
                if (dest.name in owned and not is_link_like(dest) and dest.is_file()
                        and _digest(dest) == owned[dest.name] and filecmp.cmp(source, dest, shallow=False)):
                    if not retain_source:
                        source.unlink()
                    return dest
                suffix += 1
                dest = archive_dir / f"{source.stem}~{suffix}{source.suffix}"
        try:
            with output, source.open("rb") as data:
                shutil.copyfileobj(data, output)
            self._update_archive_manifest(
                manifest, dest.name, old_version, new_version, summary, dest.stat().st_size,
            )
            owned[dest.name] = _digest(dest)
            _save_managed_packages(archive_dir, owned)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        if not retain_source:
            source.unlink()
        return dest

    @studio_action(lambda self: self._project_root, ValueError)
    def publish_package(self, prepared: Path, destination: Path, product_name: str, version: str, summary: str) -> None:
        """Publish under the delivery lock. Legacy or replaced live files keep their names."""
        live = _managed_packages(self._package_dir, recover_switch=True)
        digest = _digest(prepared)
        if destination.exists():
            if live.get(destination.name) != _digest(destination):
                raise ValueError(f"同名 ZIP 缺少与内容相符的托管登记，已保留原件: {destination.name}")
            if live[destination.name] != digest:
                self.archive_package(version, version, summary, package_path=destination, retain_source=True)

        previous = [
            p for p in self.package_paths() if p != destination
            and p.name.rsplit("_V", 1)[0] == product_name and p.name in live
            and _digest(p) == live[p.name]
        ]
        # Keep the accepted receipt until the atomic rename succeeds. A fresh process can
        # resolve the pending switch against the bytes actually visible at this name.
        _save_managed_packages(self._package_dir, live, pending={"name": destination.name, "sha256": digest})
        try:
            prepared.replace(destination)
        except OSError:
            _save_managed_packages(self._package_dir, live)
            raise
        live[destination.name] = digest
        _save_managed_packages(self._package_dir, live)
        for old in previous:
            old_version = old.stem.rsplit("_V", 1)[1].rsplit("_", 1)[0]
            self.archive_package(old_version, version, summary, package_path=old, retain_source=True)
            prior_digest = live.pop(old.name)
            _save_managed_packages(self._package_dir, live)
            try:
                old.unlink()
            except OSError:
                live[old.name] = prior_digest
                _save_managed_packages(self._package_dir, live)
                raise

    def package_paths(self) -> list[Path]:
        return sorted(
            path for path in check_local(self._package_dir).iterdir()
            if _PACKAGE.fullmatch(path.name) and not is_link_like(path) and path.is_file()
        )

    def _archive_entries(self, archive_type: str, *, managed_only: bool = False) -> list[Path]:
        if archive_type not in {"delivery", "package"}:
            raise ValueError(f"无效归档类型: {archive_type}")
        archive_dir = check_local(check_local(self._delivery_dir) / DIR_ARCHIVE)
        if not archive_dir.is_dir():
            return []
        if archive_type == "package" and managed_only:
            owned = _managed_packages(archive_dir)
            return [
                entry for entry in archive_dir.iterdir()
                if entry.name in owned and entry.suffix.lower() == ".zip"
                and not is_link_like(entry) and entry.is_file() and _digest(entry) == owned[entry.name]
            ]
        known_zips: set[str] = set()
        manifest = check_local(archive_dir / ARCHIVE_MANIFEST_FILENAME)
        if archive_type == "package" and manifest.is_file():
            for line in manifest.read_text(encoding="utf-8-sig").splitlines():
                fields = line.split("|")
                if len(fields) >= 7:
                    known_zips.add(fields[1].strip())
        selected = []
        for entry in archive_dir.iterdir():
            if is_link_like(entry):
                continue
            if archive_type == "package":
                if (entry.is_file() and entry.suffix.lower() == ".zip"
                        and (entry.name in known_zips or _PACKAGE.fullmatch(entry.name))):
                    selected.append(entry)
            else:
                info_path = entry / ARCHIVE_INFO_FILENAME
                if entry.is_dir() and not is_link_like(info_path) and info_path.is_file():
                    if "| 操作人 | auto-pm delivery |" in info_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                        selected.append(entry)
        return selected

    def list_archives(self, archive_type: str = "delivery") -> list[dict[str, Any]]:
        """列出归档版本。

        Args:
            archive_type: "delivery" 或 "package"

        Returns:
            归档信息列表，每项包含 version, date, size_mb, summary, replaced_by
        """
        results = []
        for entry in sorted(self._archive_entries(archive_type), reverse=True):
            info = self._read_archive_info(entry)
            if info:
                results.append(info)

        return results

    @studio_action(lambda self: self._project_root, ValueError)
    def restore_delivery(self, version: str) -> bool:
        """将指定归档版本恢复到 06_交付物/ 根目录。

        当前最新版本会先被归档。

        Args:
            version: 要恢复的版本号（如 V1.0.0）

        Returns:
            是否成功
        """
        archive_dir = self._delivery_dir / DIR_ARCHIVE
        if not archive_dir.exists():
            return False

        # 查找匹配的归档目录
        target = None
        for entry in archive_dir.iterdir():
            if entry.is_dir() and version in entry.name:
                target = entry
                break

        if target is None:
            return False

        # Older snapshots could contain manual attachments along with managed outputs.
        # Keep a newer, explicitly staged attachment if restoring would replace it.
        for item in target.iterdir():
            if item.name not in (*BUILD_OUTPUTS, ARCHIVE_INFO_FILENAME):
                destination = self._delivery_dir / item.name
                if destination.exists() or is_link_like(destination):
                    return False

        # 归档当前最新版本
        current_version = self._detect_current_version()
        if not current_version and any(
            (self._delivery_dir / name).exists() or is_link_like(self._delivery_dir / name)
            for name in BUILD_OUTPUTS
        ):
            return False
        if current_version:
            self.archive_delivery(
                old_version=current_version,
                new_version=version,
                summary=f"恢复归档版本 {version}",
            )

        # 恢复目标版本
        for item in target.iterdir():
            if item.name == ARCHIVE_INFO_FILENAME:
                continue
            dest = self._delivery_dir / item.name
            if dest.exists():
                if dest.is_dir():
                    shutil.rmtree(str(dest))
                else:
                    dest.unlink()
            shutil.move(str(item), str(dest))

        return True

    def clean_archives(
        self, archive_type: str = "delivery", keep: int = DEFAULT_ARCHIVE_KEEP, dry_run: bool = False
    ) -> list[Path]:
        """清理旧归档，保留最近 N 个。

        Args:
            archive_type: "delivery" 或 "package"
            keep: 保留最近的数量
            dry_run: 仅预览，不实际删除

        Returns:
            被清理的路径列表
        """
        if keep < 0:
            raise ValueError("归档保留数量不能为负数")
        def plan() -> list[Path]:
            return sorted(
                self._archive_entries(archive_type, managed_only=True),
                key=lambda entry: (entry.stat().st_mtime_ns, entry.name),
                reverse=True,
            )[keep:]

        if dry_run or not check_local(self._delivery_dir).is_dir():
            return plan()
        with self.mutation_lock():
            to_remove = plan()
            for entry in to_remove:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    # Release the name first; a later file with the same name and bytes
                    # belongs to its new owner unless our archiver registers it again.
                    owned = _managed_packages(entry.parent)
                    previous_digest = owned.pop(entry.name)
                    _save_managed_packages(entry.parent, owned)
                    try:
                        entry.unlink()
                    except OSError:
                        owned[entry.name] = previous_digest
                        _save_managed_packages(entry.parent, owned)
                        raise
            return to_remove

    # ── 状态查询 ──────────────────────────────────────

    def get_current_version(self) -> str | None:
        """检测当前 06_交付物/ 中的版本号。"""
        return self._detect_current_version()

    def get_package_info(self) -> dict[str, Any] | None:
        """获取当前交付物打包信息。"""
        if not self._package_dir.exists():
            return None

        zip_files = self.package_paths()
        if not zip_files:
            return None

        zip_path = zip_files[0]
        return {
            "name": zip_path.name,
            "size_mb": round(zip_path.stat().st_size / MB, 2),
            "modified": datetime.fromtimestamp(zip_path.stat().st_mtime).isoformat(),
        }

    def get_delivery_info(self) -> dict[str, Any] | None:
        """获取当前交付物信息。"""
        if not self._delivery_dir.exists():
            return None

        exe_dir = self._delivery_dir / "01_可执行文件"
        exe_files = list(exe_dir.rglob("*.exe")) if exe_dir.exists() else []

        total_files = sum(len(files) for _, _, files in os.walk(self._delivery_dir))

        return {
            "total_files": total_files,
            "exe_files": [str(f.relative_to(self._delivery_dir)) for f in exe_files],
            "archive_count": len(self.list_archives("delivery")),
            "package_archive_count": len(self.list_archives("package")),
        }

    # ── 内部辅助方法 ──────────────────────────────────────

    def _detect_current_version(self) -> str | None:
        """从 CHANGELOG.md 或 README.md 检测当前版本号。"""
        for doc_name in ["CHANGELOG.md", "README.md"]:
            doc_path = check_local(self._delivery_dir / doc_name)
            if doc_path.exists():
                content = doc_path.read_text(encoding="utf-8", errors="replace")  # lenient-decode: only a "## [x.y.z]" heading is looked for; a damaged file yields no version
                for line in content.splitlines():
                    if line.startswith("## [") and "]" in line:
                        # 提取 ## [1.0.0] 格式的版本号
                        version = line.split("[")[1].split("]")[0]
                        if version not in ("Unreleased",):
                            return f"V{version}"
        return None

    @staticmethod
    def _write_archive_info(
        filepath: Path,
        version: str,
        size_bytes: int,
        summary: str,
        replaced_by: str,
    ) -> None:
        """写入 archive_info.md 文件。"""
        date_str = datetime.now().strftime("%Y-%m-%d")
        size_mb = round(size_bytes / MB, 2)
        content = f"""# 归档信息

| 字段 | 内容 |
|------|------|
| 版本号 | {version} |
| 归档日期 | {date_str} |
| 原始文件大小 | {size_mb} MB |
| 变更摘要 | {summary or "—"} |
| 被替代版本 | {replaced_by} |
| 操作人 | auto-pm delivery |
"""
        filepath.write_text(content, encoding="utf-8")

    @staticmethod
    def _update_archive_manifest(
        filepath: Path,
        filename: str,
        old_version: str,
        new_version: str,
        summary: str,
        size_bytes: int,
    ) -> None:
        """更新归档总清单。"""
        date_str = datetime.now().strftime("%Y-%m-%d")
        size_mb = round(size_bytes / MB, 2)

        with filepath.open("a+", encoding="utf-8") as manifest:
            if manifest.tell() == 0:
                manifest.write("# 交付物打包归档清单\n\n")
                manifest.write("| 文件名 | 版本 | 归档日期 | 大小 | 替代版本 | 摘要 |\n")
                manifest.write("|------|------|------|------|------|------|\n")
            manifest.write(f"| {filename} | {old_version} | {date_str} | {size_mb} MB | {new_version} | {summary or '—'} |\n")

    @staticmethod
    def _read_archive_info(entry: Path) -> dict[str, Any] | None:
        """从归档条目读取信息。"""
        info_path = entry / ARCHIVE_INFO_FILENAME if entry.is_dir() else None

        if info_path and info_path.exists():
            content = info_path.read_text(encoding="utf-8")
            for line in content.splitlines():
                if "|" in line and "版本号" in line:
                    # 简单解析 Markdown 表格
                    pass
            return {
                "path": str(entry),
                "version": entry.name,
                "date": datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d"),
                "size_mb": round(
                    (sum(
                        f.stat().st_size
                        for f in entry.rglob("*")
                        if f.is_file()
                    ) if entry.is_dir() else entry.stat().st_size) / MB, 2
                ),
                "summary": "",
                "replaced_by": "",
            }

        # 对于 ZIP 文件（非目录）
        return {
            "path": str(entry),
            "version": entry.stem,
            "date": datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d"),
            "size_mb": round(entry.stat().st_size / MB, 2),
            "summary": "",
            "replaced_by": "",
        }

    @staticmethod
    def _dir_size(path: Path) -> int:
        """计算目录总大小（字节）。"""
        if path.is_file():
            return path.stat().st_size
        return sum(
            f.stat().st_size
            for f in path.rglob("*")
            if f.is_file()
        )
