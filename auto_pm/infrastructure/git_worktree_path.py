"""Address an already validated worktree without changing its physical location."""

from __future__ import annotations

import base64
import hashlib
import ntpath
import posixpath
import re
from pathlib import PurePath, PureWindowsPath


def compact_run_station_name(slug: str) -> str:
    """The tilde reserves this directory form; a branch or ordinary Run slug cannot contain it."""
    digest = hashlib.sha256(slug.encode("utf-8")).digest()[:8]
    return "~" + base64.b32encode(digest).decode("ascii").rstrip("=").lower()


def is_compact_run_station(name: str) -> bool:
    return re.fullmatch(r"~[a-z2-7]{13}", name.lower()) is not None


def verified_compact_run_slug(name: str, branch: str) -> str:
    """Recover the original slug only when Git's actual branch matches the physical leaf."""
    prefix, _, slug = branch.partition("/")
    if prefix == "codex" and slug and compact_run_station_name(slug) == name:
        return slug
    return ""


def fits_windows_git_discovery(root: PurePath, target: PurePath) -> bool:
    """Git for Windows must read the linked marker and its admin files before loading core.longpaths."""
    if not isinstance(target, PureWindowsPath):
        return True
    discovery = (target / ".git", root / ".git" / "worktrees" / target.name / "commondir")
    return all(len(str(path).encode("utf-16-le")) // 2 < 260 for path in discovery)


def _shortest(path: PurePath, start: PurePath) -> str:
    absolute = path.as_posix()
    if isinstance(path, PureWindowsPath):
        try:
            relative = ntpath.relpath(absolute, start.as_posix()).replace("\\", "/")
        except ValueError:  # Windows cannot make a relative path between different volumes.
            return absolute
    else:
        relative = posixpath.relpath(absolute, start.as_posix())
    return min((absolute, relative), key=lambda text: len(text.encode("utf-8")))


def worktree_add_args(
    root: PurePath, target: PurePath, options: tuple[str, ...], revision: str,
    *, error_type: type[RuntimeError],
) -> tuple[str, ...]:
    """Return arguments for git -C <root>; persistent identities stay absolute.

    Git passes the spelling of <target>/.git to its checkout subprocess. Git for
    Windows' setup_explicit_git_dir rejects more than PATH_MAX - 40 UTF-8 bytes
    before filesystem access, independently of core.longpaths.
    """
    operand = _shortest(target, root)
    prefix: tuple[str, ...] = ()
    if isinstance(target, PureWindowsPath):
        if not fits_windows_git_discovery(root, target):
            raise error_type(
                "Git for Windows 启动时无法读取这个深度的工位 .git 或管理目录。"
                "请保留已有工位和账本，为新的工程选择较短的检出和个人数据路径。"
            )
        prefix = ("-c", "core.longpaths=true")
        if len((operand + "/.git").encode("utf-8")) > 220:
            # A distant private profile or another drive can have a long target
            # even relative to the original. Root Git at the verified repository
            # explicitly and execute next to the new station with a short operand.
            git_dir = _shortest(root / ".git", target.parent)
            if len(git_dir.encode("utf-8")) > 220:
                raise error_type(
                    "Git for Windows 无法同时表示原仓库和新工位的 Git 路径。"
                    "请保留原账本及工位，在较短的本机目录中为新的试用工程选择独立的检出与个人数据位置。"
                )
            prefix += ("-C", str(target.parent), f"--git-dir={git_dir}", f"--work-tree={root}")
            operand = target.name
    return (*prefix, "worktree", "add", *options, "--", operand, revision)
