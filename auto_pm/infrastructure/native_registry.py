"""Offline candidate for new, single-checkout personal projects. Never a migration.

Only built-in creation can record birth. Only initial Git conversion can seal that
birth into its own new Git directory. Neither receipt is an approval or a key.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import yaml

from auto_pm.contracts.protected_files import PROTECTED_APPROVER_REGISTRY_PATHS
from auto_pm.infrastructure import personal_workspace as personal
from auto_pm.infrastructure.control_root_guard import (
    is_link_like,
    require_control_root,
    require_safe_workspace_path,
)

# No runtime override. Legacy clients do not enforce provenance for all downstream records.
ENABLED = False
OLD, NEW = PROTECTED_APPROVER_REGISTRY_PATHS
_SEAL = "auto-pm-personal-origin"
_PENDING = _SEAL + ".pending"
_TEAM = personal.TEAM_REGISTRY.as_posix()
_DECLARATION = "_auto_pm_personal_birth"
_ERROR = "无法核实新建个人工程、原 Git 绑定或唯一登记来源。请核对原控制根，勿重新登记。"


def _require(condition: bool) -> None:
    if not condition:
        raise personal.PersonalWorkspaceError(_ERROR)


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _digest(*items: str) -> str:
    return hashlib.sha256("\0".join(items).encode("utf-8")).hexdigest()


def _receipt(root: Path) -> Path:
    base = personal.personal_data_directory() / "native-origins"
    path = base / _digest(os.path.normcase(str(root)))
    return require_safe_workspace_path(Path(path.anchor), path, label="个人工程建项依据")


def _regular(path: Path) -> None:
    meta = path.lstat()
    _require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1)


def _birth(root: Path, *, creating: bool = False) -> str:
    answers = require_safe_workspace_path(root, root / ".copier-answers.yml", label="工程身份")
    _regular(answers)
    try:
        data = yaml.safe_load(answers.read_text("utf-8"))
    except yaml.YAMLError as error:
        raise personal.PersonalWorkspaceError(_ERROR) from error
    pid = data.get("project_id") if isinstance(data, dict) else None
    if not isinstance(pid, str) or not pid.strip():
        raise personal.PersonalWorkspaceError(_ERROR)
    plain, _ = personal.checkout_identities(root)
    birth = _digest("native-v1", os.path.normcase(str(root)), plain, pid)
    _require(isinstance(data, dict) and (
        _DECLARATION not in data if creating else data.get(_DECLARATION) == birth
    ))
    return birth


def verified_birth(root: Path) -> str | None:
    """The template declaration can veto legacy classification, never authorize a root."""
    record = _receipt(root)
    try:
        if not _exists(record):
            answers = root / ".copier-answers.yml"
            if _exists(answers):
                _regular(answers)
                with answers.open("rb") as stream:
                    key = _DECLARATION.encode() + b":"
                    _require(not any(line.startswith(key) for line in stream))
            return None
        _regular(record)
        birth = _birth(root)
        _require(record.read_text("ascii") == birth)
        return birth
    except (OSError, ValueError) as error:
        raise personal.PersonalWorkspaceError(_ERROR) from error


def require_initial_source(root: Path) -> bool:
    """Check before preview and again before publishing Git. Never repair missing evidence."""
    birth = verified_birth(root)
    if birth is None:
        _require(not _exists(root / NEW) and not personal.has_native_slot(root))
        return False
    _require(ENABLED and _independent(root) and not _exists(root / NEW))
    return True


def _independent(root: Path) -> bool:
    return (
        not personal.has_git_boundary(root.parent)
        and personal.enclosing_personal_workspace(root) is None
        and not any(
            personal.has_studio_markers(p) or _exists(p / OLD) or _exists(p / NEW)
            for p in root.parents
        )
        and not personal.has_studio_markers(root)
        and not _exists(root / OLD)
    )


def reserve_creation(root: Path, template: Path, *, overwrite: bool) -> str | None:
    """Only an exclusive mkdir at the original copy operation can start the chain."""
    if not ENABLED or overwrite:
        return None
    builtins = Path(__file__).resolve().parents[1] / "templates"
    if template not in (builtins / "python-starter", builtins / "plc-starter"):
        return None
    root = require_safe_workspace_path(Path(root.anchor), root, label="新建目录")
    if not _independent(root):
        return None
    _require(not _exists(_receipt(root)))
    if personal.personal_state_root(root, include_detached=True) is not None:
        return None
    root.mkdir(parents=True, exist_ok=False)
    return personal.checkout_identity(root)


def finish_creation(root: Path, identity: str) -> None:
    _require(_independent(root) and not _exists(root / ".git") and not _exists(root / NEW))
    _require(personal.checkout_identity(root) == identity)
    path = _receipt(root)
    _require(not path.is_relative_to(root) and not root.is_relative_to(path.parent))
    personal.require_no_legacy_ledger(root)
    birth = _birth(root, creating=True)
    # Existing generated metadata records the intent even if the external receipt is lost.
    # It is not a second approver registry or a source of approval authority.
    with (root / ".copier-answers.yml").open("r+b") as answers:
        answers.seek(0, os.SEEK_END)
        answers.write(f"\n{_DECLARATION}: '{birth}'\n".encode("ascii"))
        answers.flush()
        os.fsync(answers.fileno())
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("x", encoding="ascii") as stream:
        stream.write(birth)


def _seal(root: Path, git_dir: Path) -> str:
    birth = verified_birth(root)
    if not birth:
        raise personal.PersonalWorkspaceError(_ERROR)
    return _digest(birth, personal.checkout_identity(git_dir))


def stage_initial_layout(root: Path, git_dir: Path) -> None:
    """Called only in the initialize branch, before publishing the empty Git directory."""
    if not require_initial_source(root):
        return
    _require(_independent(root) and not _exists(root / ".git") and not _exists(root / NEW))
    slot = personal.personal_state_root(root)
    _require(slot is not None and not personal.rebound_git_identity(slot))
    with (git_dir / _PENDING).open("x", encoding="ascii") as stream:
        stream.write(_seal(root, git_dir))


def finish_initial_layout(root: Path, slot: Path) -> None:
    """Only the original initialize call may finish. Recovery never completes enrollment."""
    git_dir = root / ".git"
    pending = git_dir / _PENDING
    if not require_initial_source(root):
        _require(not _exists(pending) and not _exists(git_dir / _SEAL))
        return
    _require(_independent(root) and require_control_root(root) == root)
    _require(
        personal.personal_state_root(root) == slot
        and personal.rebound_git_identity(slot) == personal.checkout_identity(root)
    )
    _regular(pending)
    _require(not _exists(git_dir / _SEAL) and pending.read_text("ascii") == _seal(root, git_dir))
    pending.rename(git_dir / _SEAL)


def origin(root: Path, git: Callable[..., subprocess.CompletedProcess[bytes]]) -> str | None:
    """Return a bound source, None for legacy, or refuse ambiguity. Never infer from an empty repo."""

    def read(*args: str) -> bytes:
        result = git("--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects", *args)
        _require(not result.returncode and not result.stderr)
        return result.stdout

    def absent(*names: str) -> bool:
        paths = [f":(icase,literal){name}" for name in names]
        return not (
            read("ls-files", "-z", "--", *paths)
            or read("rev-list", "-1", "--full-history", "--all", "--reflog", "--", *paths)
        )

    # Disabling enrollment must never turn an unknown source into a legacy authority.
    git_dir = root / ".git"
    marker = git_dir / _SEAL
    has_git = _exists(git_dir)
    if has_git:
        _require(git_dir.is_dir() and not is_link_like(git_dir))
        _require(not _exists(git_dir / _PENDING))
    target = require_safe_workspace_path(root, root / NEW, label="个人批准登记")
    receipt = _receipt(root)
    if not _exists(receipt) and not _exists(marker):
        _require(not _exists(target) and verified_birth(root) is None)
        _require(not personal.has_native_slot(root))
        if has_git:
            scope = read("rev-parse", "--show-toplevel", "--is-shallow-repository")
            top, _, depth = scope.removesuffix(b"\n").rpartition(b"\n")
            _require(depth == b"false" and Path(top.decode("utf-8")).resolve(strict=True) == root)
            _require(absent(NEW))
        _require(has_git == _exists(git_dir))
        _require(not any(_exists(p) for p in (receipt, marker, git_dir / _PENDING, target)))
        return None
    _require(ENABLED)
    _require(_independent(root) and require_control_root(root) == root)
    slot = personal.personal_state_root(root)
    plain, current = personal.checkout_identities(root)
    if slot is None:
        raise personal.PersonalWorkspaceError(_ERROR)
    _require(
        slot.name == plain[:24]
        and plain != current
        and personal.rebound_git_identity(slot) == current
    )
    _require(
        not personal.personal_root_archived(slot) and not personal._slot_has_local_children(slot)
    )
    _regular(marker)
    seal = _seal(root, root / ".git")
    _require(marker.read_text("ascii") == seal)
    _require(read("rev-parse", "--is-shallow-repository") == b"false\n" and absent(OLD, _TEAM))
    if _exists(target):
        _regular(target)
    return _digest(seal, current)
