"""Account-local bindings between an explicitly opened checkout and its private records.

A lookup never registers a workspace or reads a pointer from the checkout. The
checkout and Git governance root are unchanged. Only the data destination moves.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    is_link_like,
    require_governed_worktree,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.ledger_binding import BINDING_FILE


class PersonalWorkspaceError(RuntimeError):
    """The personal workspace could not be identified safely."""


def _data_home() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


@lru_cache(maxsize=256)
def _linux_birth(path: Path, device: int, inode: int, ctime_ns: int) -> str:
    """Python's Linux stat omits birth time. Cache by change time to handle replacement."""
    try:
        value = subprocess.run(
            ["/usr/bin/stat", "--format=%w", "--", str(path)], capture_output=True,
            check=True, timeout=4, env={**os.environ, "TZ": "UTC0", "LC_ALL": "C"},
        ).stdout.decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise PersonalWorkspaceError("无法核实这个目录的创建身份，个人账本未绑定。") from error
    if not value or value == "-":
        raise PersonalWorkspaceError("这个文件系统未提供目录的创建时间，不能可靠区分同一位置的两份检出。")
    return value


def _file_identity(path: Path) -> str:
    metadata = path.stat()
    birth = getattr(metadata, "st_birthtime_ns", None)
    if birth is None and hasattr(metadata, "st_birthtime"):
        birth = str(metadata.st_birthtime)
    if birth is None and os.name == "nt":  # On supported Python 3.11, ctime is NTFS creation time.
        birth = metadata.st_ctime_ns
    if birth is None and sys.platform.startswith("linux"):
        birth = _linux_birth(path, metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns)
    if birth is None or not metadata.st_ino:
        raise PersonalWorkspaceError("无法可靠识别本地工程，请使用具有稳定目录身份的本地文件系统。")
    return f"{metadata.st_dev}/{metadata.st_ino}/{birth}"


def checkout_identity(root: Path) -> str:
    # A reclone can replace .git while preserving the outer directory, or replace both.
    identity = _file_identity(root)
    marker = root / ".git"
    if os.path.lexists(marker):
        if is_link_like(marker) or not marker.is_dir():
            raise PersonalWorkspaceError("请选择原始工程检出目录。关联工作树请通过原工程打开。")
        identity += "/" + _file_identity(marker)
    return _digest(identity)


def personal_data_directory() -> Path:
    """Product-owned user data directory; observing its path never creates it."""
    home = _data_home()
    if not home.is_absolute():
        raise PersonalWorkspaceError("用户数据目录必须是绝对路径。")
    return home.resolve() / "auto-pm"


def _path_bucket(root: Path) -> Path:
    return personal_data_directory() / "personal-workspaces" / _digest(os.path.normcase(str(root)))[:24]


def _require_separate(root: Path, bucket: Path) -> None:
    if bucket.is_relative_to(root) or root.is_relative_to(bucket.parent):
        raise PersonalWorkspaceError("个人数据目录与工程相互重叠，请选择工程文件夹或独立的用户数据目录。")
    require_safe_workspace_path(Path(bucket.anchor), bucket, label="个人数据目录")
    # This only chooses a storage destination. ApprovalProofService continues
    # to check the original engineering root and every ancestral .git marker.
    for parent in (bucket, *bucket.parents):
        marker = parent / ".git"
        if os.path.lexists(marker) and (
            is_link_like(marker) or not marker.is_dir() or next(marker.iterdir(), None) is not None
        ):
            raise PersonalWorkspaceError("所选个人数据目录位于 Git 仓库内。请使用工程仓库以外的用户数据目录。")


def require_no_legacy_ledger(root: Path) -> None:
    ledger = root / ".auto-pm" / "continuity.db"
    candidates = [root / BINDING_FILE, ledger, *(Path(f"{ledger}{s}") for s in ("-wal", "-shm", "-journal"))]
    if any(os.path.lexists(candidate) for candidate in candidates):
        raise PersonalWorkspaceError("工程内有旧账本或外部绑定。请先核对归属并备份，保留现有工作；暂不启用个人账本。")


def _identity_record(slot: Path) -> dict[str, object]:
    path = require_safe_workspace_path(Path(slot.anchor), slot / "identity.json", label="个人账本身份")
    if not stat.S_ISREG(path.stat().st_mode):
        raise PersonalWorkspaceError("个人账本身份记录不是普通文件。")
    with path.open(encoding="utf-8") as stream:
        content = stream.read(16_385)
    if len(content) > 16_384:
        raise PersonalWorkspaceError("个人账本身份记录过大。")
    recorded = json.loads(content)
    if not isinstance(recorded, dict):
        raise PersonalWorkspaceError("个人账本身份记录无效。")
    return recorded


def _read_slot(slot: Path, root: Path, identity: str) -> Path:
    if _identity_record(slot) != {"schema": 1, "checkout": os.path.normcase(str(root)), "identity": identity}:
        raise PersonalWorkspaceError("个人账本身份与当前工程不匹配，旧记录已保留。")
    require_no_legacy_ledger(root)
    return slot


def _managed_worktree_slot(path: Path, registry: Path) -> Path:
    # Only the stations the application creates under an already registered
    # user's directory may inherit that binding. Keep all control-root guards.
    relative = path.relative_to(registry)
    if len(relative.parts) != 5 or relative.parts[2:4] != (".auto-pm", "worktrees"):
        raise PersonalWorkspaceError("这个位置在驾驶舱的个人数据目录内，请打开工程目录。")
    slot = registry.joinpath(*relative.parts[:2])
    owner = _identity_record(slot).get("checkout")
    if not isinstance(owner, str) or not Path(owner).is_absolute() or Path(owner).is_relative_to(registry):
        raise PersonalWorkspaceError("此工位无法关联到原工程，个人账本已保留。")
    if personal_state_root(owner) != slot:
        raise PersonalWorkspaceError("该工位的原工程及个人账本身份不符。")
    require_governed_worktree(owner, path, allow_external_linked=True)
    require_no_legacy_ledger(path)
    return slot


def personal_state_root(workspace_root: str | Path) -> Path | None:
    """Look up the current user's explicit binding; an ambiguous binding raises, never falls back."""
    try:
        root = Path(workspace_root).resolve()
        bucket = _path_bucket(root)
        if root.is_relative_to(bucket.parent):
            return _managed_worktree_slot(root, bucket.parent)
        if not os.path.lexists(bucket):
            return None
        _require_separate(root, bucket)
        identity = checkout_identity(root)
        # Short on-disk names leave room for project files below Windows Git worktrees.
        slot = bucket / identity[:24]
        if not slot.exists():
            raise PersonalWorkspaceError("此位置的本地工程已更换。请重新选择工程；前一份工程的个人记录已保留。")
        return _read_slot(slot, root, identity)
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError(f"无法核实个人工作区：{error}") from error


def enclosing_personal_workspace(folder: Path) -> Path | None:
    """Find the existing studio controlling a nested folder without enrolling anything."""
    return next((parent for parent in folder.resolve().parents if personal_state_root(parent) is not None), None)


def register_personal_workspace(workspace_root: str | Path) -> Path:
    """Bind an explicit selection. Concurrent openers publish one complete immutable identity."""
    try:
        root = Path(workspace_root).resolve(strict=True)
        if not root.is_dir():
            raise PersonalWorkspaceError("选择的个人工程必须是目录。")
        bucket = _path_bucket(root)
        _require_separate(root, bucket)
        require_no_legacy_ledger(root)
        identity = checkout_identity(root)
        # Short on-disk names leave room for project files below Windows Git worktrees.
        slot = bucket / identity[:24]
        if not slot.exists():
            enclosing = enclosing_personal_workspace(root)
            if enclosing is not None:
                raise PersonalWorkspaceError(f"此目录已属于个人工作空间，请从原工作空间打开：{enclosing}")
            if bucket.parent.is_dir() and any(
                other != slot for other in bucket.parent.glob(f"*/{slot.name}")
            ):
                raise PersonalWorkspaceError("这个工程的位置已移动，个人记录仍在原绑定处；请先核对旧位置再接续。")
            bucket.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".opening-", dir=bucket) as temporary:
                staged = Path(temporary) / "workspace"
                staged.mkdir(mode=0o700)
                record = {"schema": 1, "checkout": os.path.normcase(str(root)), "identity": identity}
                (staged / "identity.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
                try:
                    staged.rename(slot)
                except OSError:
                    if not slot.is_dir():
                        raise
        return _read_slot(slot, root, identity)
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError(f"无法绑定个人工作区：{error}") from error


def private_checkout_root(path: Path) -> Path | None:
    """Resolve a control slot or managed station back to the original enrolled checkout."""
    registry = _path_bucket(path).parent
    if not path.is_relative_to(registry):
        return None
    parts = path.relative_to(registry).parts
    if len(parts) < 2:
        raise PersonalWorkspaceError("请选择原工程，不能从个人数据上级目录发起业务操作。")
    slot = registry.joinpath(*parts[:2])
    owner = _identity_record(slot).get("checkout")
    if not isinstance(owner, str) or not Path(owner).is_absolute() or Path(owner).is_relative_to(registry):
        raise PersonalWorkspaceError("个人账本无法关联到原工程。")
    if personal_state_root(owner) != slot:
        raise PersonalWorkspaceError("个人账本与当前工程检出身份不符。")
    if path != slot:
        if len(parts) < 5 or parts[2:4] != (".auto-pm", "worktrees"):
            raise PersonalWorkspaceError("不能从账本的内部目录发起业务操作。")
        _managed_worktree_slot(registry.joinpath(*parts[:5]), registry)
    return Path(owner)


def runtime_data_root(workspace_root: str | Path) -> Path:
    """Directory for checkout-owned runtime files; existing team roots retain their layout."""
    root = Path(workspace_root).resolve()
    return (personal_state_root(root) or root) / ".auto-pm"


def has_git_boundary(workspace_root: str | Path) -> bool:
    """Detect Git markers, including unreadable markers, along the original path."""
    root = Path(workspace_root).resolve()
    for directory in (root, *root.parents):
        try:
            (directory / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise PersonalWorkspaceError("无法核验工程的 Git 边界，个人草稿未改动。") from error
        return True
    return False


def is_plain_personal_workspace(workspace_root: str | Path) -> bool:
    """True only for an explicitly bound, standalone folder without any enclosing Git marker."""
    return personal_state_root(workspace_root) is not None and not has_git_boundary(workspace_root)
