"""Select the current delivery inputs independently of the co-located archive and ZIP."""

from __future__ import annotations

import stat
from collections.abc import Iterable, Iterator
from pathlib import Path, PureWindowsPath

from auto_pm.application.delivery.constants import DIR_ARCHIVE, DIR_EXECUTABLE, DIR_RELEASE_NOTES
from auto_pm.infrastructure.control_root_guard import is_link_like

ROOT_DOCUMENTS = ("CHANGELOG.md", "README.md")
BUILD_OUTPUTS = (DIR_EXECUTABLE, DIR_RELEASE_NOTES, *ROOT_DOCUMENTS)


def check_component(value: str) -> None:
    if (
        not value.strip()
        or value in {".", ".."}
        or value.endswith((" ", "."))
        or any(ord(char) < 32 for char in value)
        or any(char in value for char in '/\\:*?"<>|')
        or PureWindowsPath(value).is_reserved()
    ):
        raise ValueError(f"名称不能作为单个文件名使用: {value!r}")


def check_local(path: Path) -> Path:
    if is_link_like(path):
        raise ValueError(f"交付路径不能是链接或重解析点: {path}")
    return path


def _private(name: str) -> bool:
    name = name.casefold()
    return name.startswith(".") or name in {
        "pm_session.md",
        "continuity.db",
        "continuity.db-wal",
        "continuity.db-shm",
    }


def staged_tree(root: Path) -> Iterator[Path]:
    """Read regular payload files only; fail visibly if an included asset points elsewhere."""
    for item in sorted(check_local(root).iterdir()):
        if _private(item.name):
            continue
        mode = check_local(item).stat().st_mode
        if stat.S_ISDIR(mode):
            yield from staged_tree(item)
        elif stat.S_ISREG(mode):
            yield item
        else:
            raise ValueError(f"无法打包非常规文件: {item}")


def package_files(root: Path, version: str, include_files: Iterable[str]) -> list[Path]:
    """Use the same layout as delivery build. Extra staged assets must be selected by name."""
    check_local(root)
    files: set[Path] = set()
    executable = check_local(root / DIR_EXECUTABLE)
    if executable.is_dir():
        files.update(staged_tree(executable))

    notes = check_local(root / DIR_RELEASE_NOTES)
    for doc in [
        *(root / name for name in ROOT_DOCUMENTS),
        notes / f"{version}_更新说明.md",
        notes / f"01_交付清单_DEL-{version}.md",
    ]:
        if check_local(doc).is_file():
            files.add(doc)
    for value in include_files:
        # Reject both Windows and POSIX absolute/parent paths even on a different packaging OS.
        relative = PureWindowsPath(value)
        if not relative.parts or relative.anchor or ".." in relative.parts:
            raise ValueError(f"附加文件须为交付目录内的相对文件名: {value}")
        if relative.parts[0].casefold() == DIR_ARCHIVE.casefold() or (
            len(relative.parts) == 1 and relative.suffix.casefold() == ".zip"
        ):
            raise ValueError(f"归档或输出包不能作为交付输入: {value}")
        target = root
        for part in relative.parts:
            check_component(part)
            if _private(part):
                raise ValueError(f"私人记录不能作为交付输入: {value}")
            target = check_local(target / part)
        if not target.is_file():
            raise ValueError(f"未找到附加文件: {value}")
        files.add(target)
    return sorted(files)
