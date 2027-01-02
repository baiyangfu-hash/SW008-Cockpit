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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from auto_pm.contracts.business_type import (
    InvalidBusinessTypeError,
    get_business_type,
    normalize_business_type,
)
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    PathAccessDeniedError,
    is_link_like,
    require_control_root,
    require_governed_worktree,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.ledger_binding import BINDING_FILE


class PersonalWorkspaceError(RuntimeError):
    """The personal workspace could not be identified safely."""


class PersonalRegistrationAccessError(PersonalWorkspaceError):
    """The current session cannot read its account-local registration."""


class _MissingManagedGitError(PersonalWorkspaceError):
    """The original directory was verified, but its previously bound Git is gone."""

    def __init__(self, slot: Path) -> None:
        super().__init__("受管 Git 身份已改变或存在重复登记，原账本已保留。")
        self.slot = slot


@contextmanager
def personal_registration_access() -> Iterator[None]:
    try:
        yield
    except (PermissionError, PathAccessDeniedError) as error:
        raise PersonalRegistrationAccessError("当前会话无法读取个人登记。") from error


def _registration_exists(path: Path) -> bool:
    with personal_registration_access():
        try:
            path.lstat()
        except FileNotFoundError:
            return False
    return True


TEAM_REGISTRY = Path("SYS-2026-001_WorkspaceGovernance", "workspace_registry.json")
_GIT_BINDING = Path("managed-git", "identity.json")
_BUSINESS_TYPE_BINDING = Path("business-type", "registration.json")
_STACK_BINDING = Path("stack", "registration.json")
CONTROLLED_PERSONAL_STACKS: frozenset[str] = frozenset({"python", "plc"})
_DETACHED = "detached"
_ARCHIVED = "archived"


@dataclass(frozen=True)
class GitRebindPlan:
    root: Path
    slot: Path
    git_identity: str
    detached: bool = False

    @property
    def project_id(self) -> str:
        return f"LOCAL-{self.slot.name[:16].upper()}"


def _data_home() -> Path:
    platform = sys.platform
    if platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    if platform == "darwin":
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
    if birth is None:
        birthtime = getattr(metadata, "st_birthtime", None)
        if birthtime is not None:
            birth = str(birthtime)
    if birth is None and os.name == "nt":  # On supported Python 3.11, ctime is NTFS creation time.
        birth = metadata.st_ctime_ns
    if birth is None and sys.platform.startswith("linux"):
        birth = _linux_birth(path, metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns)
    if birth is None or not metadata.st_ino:
        raise PersonalWorkspaceError("无法可靠识别本地工程，请使用具有稳定目录身份的本地文件系统。")
    return f"{metadata.st_dev}/{metadata.st_ino}/{birth}"


def require_original_workstation(path: Path, run_created_at: str) -> None:
    """A newly created directory or copied Git pointer cannot belong to the already recorded Run."""
    started = datetime.fromisoformat(run_created_at)
    if started.tzinfo is None:
        raise PersonalWorkspaceError("原 Run 登记时间缺少时区")
    for item in (path, path / ".git"):
        metadata = item.stat()
        birth = getattr(metadata, "st_birthtime", None)
        if birth is None and os.name == "nt":
            birth = metadata.st_ctime  # Python 3.11 on NTFS
        if birth is not None:
            created = datetime.fromtimestamp(birth, UTC)
        elif sys.platform.startswith("linux"):
            created = datetime.fromisoformat(_linux_birth(item, metadata.st_dev, metadata.st_ino, metadata.st_ctime_ns))
        else:
            raise PersonalWorkspaceError("此文件系统无法核对工位创建时间")
        if created > started:
            raise PersonalWorkspaceError("此路径的工位在原 Run 登记后已被替换")


def checkout_identities(root: Path) -> tuple[str, str]:
    # A reclone can replace .git while preserving the outer directory, or replace both.
    root_identity = identity = _file_identity(root)
    marker = root / ".git"
    if os.path.lexists(marker):
        if is_link_like(marker) or not marker.is_dir():
            raise PersonalWorkspaceError("请选择原始工程检出目录。关联工作树请通过原工程打开。")
        identity += "/" + _file_identity(marker)
    return _digest(root_identity), _digest(identity)


def checkout_identity(root: Path) -> str:
    return checkout_identities(root)[1]


def personal_data_directory() -> Path:
    """Product-owned user data directory; observing its path never creates it."""
    home = _data_home()
    if not home.is_absolute():
        raise PersonalWorkspaceError("用户数据目录必须是绝对路径。")
    return home.resolve() / "auto-pm"


def _path_bucket(root: Path) -> Path:
    with personal_registration_access():
        return personal_data_directory() / "personal-workspaces" / _digest(os.path.normcase(str(root)))[:24]


def _require_separate(root: Path, bucket: Path) -> None:
    if bucket.is_relative_to(root) or root.is_relative_to(bucket.parent):
        raise PersonalWorkspaceError("个人数据目录与工程相互重叠，请选择工程文件夹或独立的用户数据目录。")
    with personal_registration_access():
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


def _identity_record(slot: Path, name: Path = Path("identity.json")) -> dict[str, object]:
    with personal_registration_access():
        path = require_safe_workspace_path(Path(slot.anchor), slot / name, label="个人账本身份")
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise PersonalWorkspaceError("个人账本身份记录不是普通文件。")
        with path.open(encoding="utf-8") as stream:
            content = stream.read(16_385)
    if len(content) > 16_384:
        raise PersonalWorkspaceError("个人账本身份记录过大。")
    recorded = json.loads(content)
    if not isinstance(recorded, dict):
        raise PersonalWorkspaceError("个人账本身份记录无效。")
    return recorded


def has_native_slot(root: Path) -> bool:
    """A previously sealed personal slot is an independent reason to stop legacy selection."""
    bucket = _path_bucket(root)
    if not _registration_exists(bucket):
        return False
    plain, _ = checkout_identities(root)
    slot = bucket / plain[:24]
    return _registration_exists(slot) and _identity_record(slot).get("schema") == 2


def _slot_record(root: Path, identity: str, *, creating: bool = False) -> dict[str, object]:
    from auto_pm.infrastructure import native_registry

    record: dict[str, object] = {"schema": 1, "checkout": os.path.normcase(str(root)), "identity": identity}
    birth = native_registry.verified_birth(root)
    if birth:
        if creating and (not native_registry.ENABLED or has_git_boundary(root)):
            raise PersonalWorkspaceError("请核对建项时的原目录及个人登记，勿另建绑定。")
        record.update(schema=2, native_birth=birth)
    return record


def _read_slot(slot: Path, root: Path, identity: str) -> Path:
    if _identity_record(slot) != _slot_record(root, identity):
        raise PersonalWorkspaceError("个人账本身份与当前工程不匹配，旧记录已保留。")
    require_no_legacy_ledger(root)
    return slot


def _read_binding(root: Path, bucket: Path, plain: str, current: str) -> Path | None:
    original = bucket / plain[:24]
    direct = bucket / current[:24]
    if not _registration_exists(original):
        if not _registration_exists(direct):
            return None
        _read_slot(direct, root, current)
        if rebound_git_identity(direct) not in ("", current):
            raise PersonalWorkspaceError("受管 Git 身份已改变，原账本已保留。")
        return direct
    _read_slot(original, root, plain)
    if _registration_exists(original / _GIT_BINDING.parent):
        if plain == current:
            raise _MissingManagedGitError(original)
        if (
            direct == original or _registration_exists(direct)
            or _identity_record(original, _GIT_BINDING) != {"schema": 1, "git_identity": current}
        ):
            raise PersonalWorkspaceError("受管 Git 身份已改变或存在重复登记，原账本已保留。")
    elif plain != current:
        raise PersonalWorkspaceError("同一路径的原登记尚未绑定当前 Git。请到工程中心预览并恢复原登记。")
    return original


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


def personal_state_root(workspace_root: str | Path, *, include_detached: bool = False) -> Path | None:
    """Look up the current user's explicit binding; an ambiguous binding raises, never falls back."""
    try:
        root = Path(workspace_root).resolve()
        bucket = _path_bucket(root)
        if root.is_relative_to(bucket.parent):
            return _managed_worktree_slot(root, bucket.parent)
        if not _registration_exists(bucket):
            return None
        _require_separate(root, bucket)
        slot = _read_binding(root, bucket, *checkout_identities(root))
        if slot is None:
            raise PersonalWorkspaceError("此位置的本地工程已更换。请重新选择工程；前一份工程的个人记录已保留。")
        if not include_detached and _registration_exists(slot / _DETACHED):
            raise PersonalWorkspaceError("此工程已解除接管。请从工程中心确认重新接管；个人记录已保留。")
        return slot
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError("无法核实个人工作区的登记或工程路径，请在工程中心核对原记录。") from error


def _slot_has_local_children(slot: Path) -> bool:
    children = slot / "local-projects"
    with personal_registration_access():
        if not _registration_exists(children):
            return False
        if is_link_like(children) or not children.is_dir():
            return True
        return any(children.iterdir())


def has_studio_markers(root: Path) -> bool:
    """A team roster or an in-place studio journal remains authoritative on its own."""
    return _registration_exists(root / TEAM_REGISTRY) or any(
        _registration_exists(root / ".auto-pm" / name)
        for name in ("studio-state-established", "studio-state.sqlite")
    )


def _enclosing_registration(parent: Path) -> bool:
    if has_studio_markers(parent):
        return True
    try:
        slot = personal_state_root(parent, include_detached=True)
    except _MissingManagedGitError as error:
        # Only a previously managed, positively identified, detached directory
        # may outlive its Git marker. Never suppress other lookup failures.
        slot = error.slot
        if _registration_exists(parent / ".git") or not _registration_exists(slot / _DETACHED):
            raise
        binding = _identity_record(slot, _GIT_BINDING)
        identity = binding.get("git_identity")
        if (binding.get("schema") != 1 or not isinstance(identity, str) or len(identity) != 64
                or any(c not in "0123456789abcdef" for c in identity)):
            raise
    if slot is None:
        return False
    detached = slot / _DETACHED
    if not _registration_exists(detached):
        return True
    with personal_registration_access():
        if (is_link_like(detached) or not detached.is_file()
                or any(other != slot for other in slot.parent.iterdir())):
            raise PersonalWorkspaceError("无法核实唯一的已解除登记。")
    if _slot_has_local_children(slot):
        raise PersonalWorkspaceError("已解除接管但仍保留子工程登记。")
    return False


def enclosing_personal_workspace(folder: Path) -> Path | None:
    """Find the existing studio controlling a nested folder without enrolling anything."""
    for parent in folder.resolve().parents:
        try:
            if _enclosing_registration(parent):
                return parent
        except PersonalRegistrationAccessError as error:
            raise PersonalRegistrationAccessError(f"上级目录 {parent} 的登记无法核验。") from error
        except (PersonalWorkspaceError, OSError, ValueError, ControlRootGuardError) as error:
            raise PersonalWorkspaceError(
                f"上级目录 {parent} 的原登记状态异常（{error}），请先在工程中心核对原父工作空间。"
            ) from error
    return None


def normalize_personal_stack(raw: str) -> str:
    """Validate and canonicalize an explicit personal stack; unknown values fail closed."""
    if not isinstance(raw, str):
        raise PersonalWorkspaceError("技术栈必须是字符串（仅允许：python、plc）。")
    normalized = raw.strip().lower()
    if normalized not in CONTROLLED_PERSONAL_STACKS:
        raise PersonalWorkspaceError(
            f"未登记的受控技术栈 {raw!r}（仅允许：python、plc）；未知技术栈不会自动放宽检查。"
        )
    return normalized


def _check_business_type_stack_compatibility(root: Path, normalized: str) -> None:
    from auto_pm.application.core.project_scanner import ProjectScanner

    known = ProjectScanner(str(root)).try_identify_project(str(root))
    if known is not None and known.stack not in ("", "unknown"):
        raise PersonalWorkspaceError(
            f"此工程已声明技术栈 {known.stack}，不能登记为受控业务类型 {normalized}。"
        )


def _check_stack_anchor_compatibility(root: Path, normalized: str) -> None:
    from auto_pm.application.core.project_scanner import ProjectScanner

    known = ProjectScanner(str(root)).try_identify_project(str(root))
    if known is not None and known.stack not in ("", "unknown"):
        if known.stack.strip().lower() != normalized:
            raise PersonalWorkspaceError(
                f"此工程已声明技术栈 {known.stack}，不能确认冲突的技术栈 {normalized}。"
            )


def _write_business_type(directory: Path, slot_name: str, normalized: str) -> None:
    """Write only to the private staging directory of this registration."""
    payload = {
        "schema": 1,
        "studio": slot_name,
        "project_id": f"LOCAL-{slot_name[:16].upper()}",
        "business_type": normalized,
    }
    with (directory / _BUSINESS_TYPE_BINDING.name).open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


def _write_stack(directory: Path, slot_name: str, normalized: str) -> None:
    """Write only to the private staging directory of this registration."""
    payload = {
        "schema": 1,
        "studio": slot_name,
        "project_id": f"LOCAL-{slot_name[:16].upper()}",
        "stack": normalized,
        "confirmed_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    with (directory / _STACK_BINDING.name).open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


def register_personal_workspace(
    workspace_root: str | Path,
    *,
    reattach: bool = False,
    business_type: str | None = None,
    stack: str | None = None,
) -> Path:
    """Bind an explicit selection. Concurrent openers publish one complete immutable identity."""
    if business_type is not None and stack is not None:
        raise PersonalWorkspaceError("受控业务类型与显式技术栈互斥，不能同时登记。")
    normalized_type: str | None = None
    if business_type is not None:
        try:
            normalized_type = normalize_business_type(business_type)
        except InvalidBusinessTypeError as error:
            raise PersonalWorkspaceError(str(error)) from error
    normalized_stack: str | None = None
    if stack is not None:
        normalized_stack = normalize_personal_stack(stack)
    try:
        root = Path(workspace_root).resolve(strict=True)
        if not root.is_dir():
            raise PersonalWorkspaceError("选择的个人工程必须是目录。")
        bucket = _path_bucket(root)
        _require_separate(root, bucket)
        require_no_legacy_ledger(root)
        plain, identity = checkout_identities(root)
        active = _read_binding(root, bucket, plain, identity)
        enclosing = enclosing_personal_workspace(root)
        if enclosing is not None:
            raise PersonalWorkspaceError(f"此目录属于已登记工作空间，请从原工作空间打开：{enclosing}")
        if active is not None:
            detached = active / _DETACHED
            if os.path.lexists(detached):
                if not reattach:
                    raise PersonalWorkspaceError("此工程已解除接管，请到工程中心确认重新接管。")
                if normalized_type is not None or normalized_stack is not None:
                    raise PersonalWorkspaceError("请先确认重新接管，再单独登记业务类型或技术栈。")
                require_safe_workspace_path(active, detached, label="解除接管记录")
                if personal_root_archived(active):
                    restore_personal_listing(root, active)
                detached.unlink(missing_ok=True)
            if normalized_type is not None:
                register_personal_business_type(root, normalized_type)
            if normalized_stack is not None:
                register_personal_stack(root, normalized_stack)
            return active
        if reattach:
            raise PersonalWorkspaceError("原登记已改变，请重新预览。")
        if normalized_type is not None:
            _check_business_type_stack_compatibility(root, normalized_type)
        if normalized_stack is not None:
            _check_stack_anchor_compatibility(root, normalized_stack)
        record = _slot_record(root, identity, creating=True)
        # Short on-disk names leave room for project files below Windows Git worktrees.
        slot = bucket / identity[:24]
        if not slot.exists():
            if bucket.parent.is_dir() and any(
                other.parent != bucket
                for key in {plain[:24], identity[:24]}
                for other in bucket.parent.glob(f"*/{key}")
            ):
                raise PersonalWorkspaceError("这个工程的位置已移动，个人记录仍在原绑定处；请先核对旧位置再接续。")
            # Stage outside the registry bucket: even an empty published bucket
            # means "replaced checkout" to personal_state_root. Never delete a winner.
            bucket.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            existing_bucket = _registration_exists(bucket)
            with tempfile.TemporaryDirectory(prefix=".opening-", dir=bucket.parent) as temporary:
                staged_bucket = Path(temporary) / "binding"
                staged_bucket.mkdir(mode=0o700)
                staged = staged_bucket / slot.name
                staged.mkdir(mode=0o700)
                (staged / "identity.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
                if normalized_type is not None:
                    btype_dir = staged / _BUSINESS_TYPE_BINDING.parent
                    btype_dir.mkdir(mode=0o700)
                    _write_business_type(btype_dir, slot.name, normalized_type)
                if normalized_stack is not None:
                    stack_dir = staged / _STACK_BINDING.parent
                    stack_dir.mkdir(mode=0o700)
                    _write_stack(stack_dir, slot.name, normalized_stack)
                _read_slot(staged, root, identity)
                if read_personal_business_type(staged) != (normalized_type or ""):
                    raise PersonalWorkspaceError("无法核实暂存的业务类型登记。")
                if read_personal_stack(staged) != (normalized_stack or ""):
                    raise PersonalWorkspaceError("无法核实暂存的技术栈登记。")
                if checkout_identities(root) != (plain, identity):
                    raise PersonalWorkspaceError("个人工程在登记期间改变，请重新核验。")
                try:
                    if existing_bucket:
                        staged.rename(slot)
                    else:
                        staged_bucket.rename(bucket)
                except OSError:
                    if not slot.is_dir():
                        raise
        active = personal_state_root(root)
        if active != slot:
            raise PersonalWorkspaceError("个人工程登记在打开期间改变，请重新核验。")
        if normalized_type is not None and read_personal_business_type(slot) != normalized_type:
            raise PersonalWorkspaceError("受控业务类型登记在打开期间改变，请重新核验。")
        if normalized_stack is not None and read_personal_stack(slot) != normalized_stack:
            raise PersonalWorkspaceError("技术栈登记在打开期间改变，请重新核验。")
        return active
    except PersonalWorkspaceError:
        raise
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError(f"无法绑定个人工作区：{error}") from error


def verify_detached_git_slot(folder: Path, slot: Path) -> GitRebindPlan:
    """Verify an existing direct binding only. The caller still checks governance."""
    root = require_safe_workspace_path(Path(folder.anchor), folder, label="原工程目录")
    plain, current = checkout_identities(root)
    bucket = _path_bucket(root)
    if (plain[:24] == current[:24] or slot != bucket / current[:24]
            or personal_state_root(root, include_detached=True) != slot):
        raise PersonalWorkspaceError("原 Git 工程登记已改变，原账本已保留。")
    require_control_root(root)
    if _identity_record(slot, _GIT_BINDING) != {"schema": 1, "git_identity": current}:
        raise PersonalWorkspaceError("受管 Git 身份已改变，原账本已保留。")
    detached = require_safe_workspace_path(slot, slot / _DETACHED, label="解除接管记录")
    if not detached.is_file() or any(other != slot and len(other.name) == 24 for other in bucket.iterdir()):
        raise PersonalWorkspaceError("无法核实唯一的已解除登记。")
    return GitRebindPlan(root, slot, current, detached=True)


def preview_git_rebind(workspace_root: str | Path) -> GitRebindPlan:
    """Prove the original directory from its pre-Git filesystem identity."""
    try:
        candidate = Path(workspace_root)
        root = require_safe_workspace_path(Path(candidate.anchor), candidate, label="原工程目录")
        bucket = _path_bucket(root)
        _require_separate(root, bucket)
        if has_git_boundary(root.parent):
            raise PersonalWorkspaceError("此工程位于另一个 Git 仓库内，请先核对原治理边界。")
        plain, current = checkout_identities(root)
        original = bucket / plain[:24]
        if plain == current or not os.path.lexists(original):
            raise PersonalWorkspaceError("无法证明当前 Git 目录属于原无 Git 工程，原账本已保留。")
        require_control_root(root)
        _read_slot(original, root, plain)
        if current[:24] == plain[:24] or os.path.lexists(bucket / current[:24]):
            raise PersonalWorkspaceError("此位置已有另一份 Git 登记，请核对两份记录；原账本已保留。")
        if os.path.lexists(original / _GIT_BINDING.parent):
            _read_binding(root, bucket, plain, current)
        detached = os.path.lexists(original / _DETACHED)
        if detached and any(other != original and len(other.name) == 24 for other in bucket.iterdir()):
            raise PersonalWorkspaceError("此位置有多份登记，请核对原记录。")
        return GitRebindPlan(root, original, current, detached)
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError(f"无法核验原工程及 Git 边界：{error}") from error


def apply_git_rebind(plan: GitRebindPlan, *, already_bound: bool = False) -> Path:
    """Publish only a binding. Retries accept the same result after an interruption."""
    try:
        def verify_plan() -> None:
            if already_bound:
                root = require_control_root(plan.root)
                if personal_state_root(root) == plan.slot and checkout_identity(root) == plan.git_identity:
                    return
            elif preview_git_rebind(plan.root) == plan:
                return
            raise PersonalWorkspaceError("工程或 Git 身份在确认后改变，请重新预览。")

        publish_git_binding(plan.slot, plan.git_identity, verify_plan)
        if personal_state_root(plan.root, include_detached=True) != plan.slot:
            raise PersonalWorkspaceError("原工程已变化，请重新核对绑定状态。")
        return plan.slot
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError("Git 保持原样，绑定未能确认。请回工程中心重新预览后安全重试。") from error


def publish_git_binding(slot: Path, identity: str, verify_plan: Callable[[], None]) -> None:
    """Publish a complete identity once, keeping every file under the original binding."""
    verify_plan()
    destination = require_safe_workspace_path(slot, slot / _GIT_BINDING.parent, label="Git 绑定记录")
    if not os.path.lexists(destination):
        with tempfile.TemporaryDirectory(prefix=".rebind-", dir=slot) as temporary:
            staged = Path(temporary) / destination.name
            staged.mkdir(mode=0o700)
            with (staged / _GIT_BINDING.name).open("w", encoding="utf-8") as stream:
                json.dump({"schema": 1, "git_identity": identity}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            verify_plan()
            try:
                staged.rename(destination)
            except OSError:
                if not os.path.lexists(destination):
                    raise
    if rebound_git_identity(slot) != identity:
        raise PersonalWorkspaceError("Git 绑定记录在确认后改变，原账本已保留。")


def rebound_git_identity(slot: Path) -> str:
    """Return the confirmed Git identity for rotating entries after rebinding."""
    if not _registration_exists(slot / _GIT_BINDING.parent):
        return ""
    identity = _identity_record(slot, _GIT_BINDING).get("git_identity")
    if not isinstance(identity, str) or len(identity) != 64:
        raise PersonalWorkspaceError("受管 Git 身份记录无效。")
    return identity


def personal_root_archived(slot: Path) -> bool:
    return _registration_exists(slot / _ARCHIVED)


def registered_personal_roots(*, include_archived: bool = True) -> tuple[tuple[Path, Path, str], ...]:
    """Return all bindings for protection and recovery. Only lobby views may filter them."""
    directory = personal_data_directory() / "personal-workspaces"
    if not directory.is_dir():
        return ()
    rows = []
    for slot in directory.glob("*/*"):
        if len(slot.parent.name) != 24 or len(slot.name) != 24:
            continue
        if not include_archived and personal_root_archived(slot):
            continue
        try:
            record = _identity_record(slot)
        except (OSError, ValueError, RuntimeError):
            continue
        checkout = record.get("checkout")
        if not isinstance(checkout, str):
            continue
        root = Path(checkout)
        if not root.is_absolute() or _path_bucket(root) != slot.parent:
            continue
        try:
            if os.path.lexists(slot / _DETACHED):
                status = "已解除接管"
            else:
                status = "已接管" if personal_state_root(root) == slot else "原绑定不可用"
        except (OSError, ValueError, RuntimeError):
            status = "原绑定不可用"
        rows.append((root, slot, status))
    return tuple(rows)


def detach_personal_root(root: Path, slot: Path) -> None:
    if slot.parent != _path_bucket(root) or _identity_record(slot).get("checkout") != os.path.normcase(str(root)):
        raise PersonalWorkspaceError("所选工程登记已改变，请重新打开工程中心。")
    flag = require_safe_workspace_path(slot, slot / _DETACHED, label="解除接管记录")
    with flag.open("xb"):
        pass


def archive_personal_root(root: Path, slot: Path) -> None:
    """Hide a detached or unavailable personal root from the lobby while preserving all ledger files."""
    if slot.parent != _path_bucket(root) or _identity_record(slot).get("checkout") != os.path.normcase(str(root)):
        raise PersonalWorkspaceError("所选工程登记已改变，请重新打开工程中心。")
    if not _registration_exists(slot / _DETACHED):
        try:
            active = personal_state_root(root)
        except PersonalRegistrationAccessError:
            raise
        except (OSError, ValueError, RuntimeError):
            active = None
        if active == slot:
            raise PersonalWorkspaceError("此工程仍在接管中，请先解除接管再移出列表。")
    archived = require_safe_workspace_path(slot, slot / _ARCHIVED, label="归档记录")
    try:
        with archived.open("xb"):
            pass
    except FileExistsError:
        pass


def restore_personal_listing(root: Path, slot: Path) -> None:
    """Restore visibility only. Neither recover Git nor change the checkout's attachment."""
    if slot.parent != _path_bucket(root) or _identity_record(slot).get("checkout") != os.path.normcase(str(root)):
        raise PersonalWorkspaceError("所选工程登记已改变，请重新打开工程中心。")
    archived = require_safe_workspace_path(slot, slot / _ARCHIVED, label="归档记录")
    archived.unlink()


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


def business_type_registration_path(slot: Path) -> Path:
    """Return the validated registration file path inside a personal studio slot."""
    with personal_registration_access():
        return require_safe_workspace_path(slot, slot / _BUSINESS_TYPE_BINDING, label="业务类型登记")


def read_personal_business_type(slot: Path) -> str:
    """Read and validate the slot-bound controlled business type, or '' when unregistered."""
    if not _registration_exists(slot / _BUSINESS_TYPE_BINDING.parent):
        return ""
    try:
        record = _identity_record(slot, _BUSINESS_TYPE_BINDING)
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError("受控业务类型登记无效或已被篡改，请核对原工程登记。") from error
    raw_type = record.get("business_type")
    spec = get_business_type(raw_type) if isinstance(raw_type, str) else None
    if (
        record.get("schema") != 1
        or record.get("studio") != slot.name
        or record.get("project_id") != f"LOCAL-{slot.name[:16].upper()}"
        or spec is None
    ):
        raise PersonalWorkspaceError("受控业务类型登记无效或已被篡改，请核对原工程登记。")
    return spec.type_id


def register_personal_business_type(workspace_root: str | Path, business_type: str) -> str:
    """Bind an explicit controlled business type into the workspace's account-local slot."""
    try:
        normalized = normalize_business_type(business_type)
    except InvalidBusinessTypeError as error:
        raise PersonalWorkspaceError(str(error)) from error
    try:
        root = Path(workspace_root).resolve(strict=True)
        if os.path.lexists(root / TEAM_REGISTRY):
            raise PersonalWorkspaceError(
                "团队受管工作空间请在原团队名册中核对工程类型，不通过个人工作区入口覆盖。"
            )
        slot = personal_state_root(root)
    except OSError as error:
        raise PersonalWorkspaceError(f"无法核验个人工程目录：{error}") from error
    if slot is None:
        raise PersonalWorkspaceError("请先显式打开并绑定该个人工程，再登记业务类型。")

    _check_business_type_stack_compatibility(root, normalized)

    existing_stack = read_personal_stack(slot)
    if existing_stack:
        raise PersonalWorkspaceError(
            f"此工程已确认技术栈 {existing_stack}，不能再登记为受控业务类型 {normalized}。"
        )

    existing = read_personal_business_type(slot)
    if existing == normalized:
        return normalized
    if existing:
        raise PersonalWorkspaceError(
            f"此工程已登记业务类型 {existing}，不能直接覆盖为 {normalized}。"
        )

    try:
        destination = require_safe_workspace_path(
            slot, slot / _BUSINESS_TYPE_BINDING.parent, label="业务类型登记"
        )
        if not os.path.lexists(destination):
            with tempfile.TemporaryDirectory(prefix=".btype-", dir=slot) as temporary:
                staged = Path(temporary) / destination.name
                staged.mkdir(mode=0o700)
                _write_business_type(staged, slot.name, normalized)
                try:
                    staged.rename(destination)
                except OSError:
                    if not os.path.lexists(destination):
                        raise
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError(f"无法保存受控业务类型登记：{error}") from error

    if read_personal_business_type(slot) != normalized:
        raise PersonalWorkspaceError("受控业务类型登记在确认后改变，请重新核对原工程。")
    return normalized


def stack_registration_path(slot: Path) -> Path:
    """Return the validated stack registration file path inside a personal studio slot."""
    with personal_registration_access():
        return require_safe_workspace_path(slot, slot / _STACK_BINDING, label="技术栈登记")


def _valid_utc_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def read_personal_stack(slot: Path) -> str:
    """Read and validate the slot-bound explicit stack, or '' when unregistered."""
    if not _registration_exists(slot / _STACK_BINDING.parent):
        return ""
    try:
        record = _identity_record(slot, _STACK_BINDING)
    except PersonalRegistrationAccessError:
        raise
    except (PersonalWorkspaceError, OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError("技术栈登记无效或已被篡改，请核对原工程登记。") from error
    raw_stack = record.get("stack")
    if (
        set(record.keys()) != {"schema", "studio", "project_id", "stack", "confirmed_at_utc"}
        or type(record.get("schema")) is not int
        or record.get("schema") != 1
        or record.get("studio") != slot.name
        or record.get("project_id") != f"LOCAL-{slot.name[:16].upper()}"
        or not isinstance(raw_stack, str)
        or raw_stack not in CONTROLLED_PERSONAL_STACKS
        or not _valid_utc_timestamp(record.get("confirmed_at_utc"))
    ):
        raise PersonalWorkspaceError("技术栈登记无效或已被篡改，请核对原工程登记。")
    return raw_stack


def register_personal_stack(workspace_root: str | Path, stack: str) -> str:
    """Bind an explicit controlled stack (python/plc) into the workspace's account-local slot."""
    normalized = normalize_personal_stack(stack)
    try:
        root = Path(workspace_root).resolve(strict=True)
        if not root.is_dir():
            raise PersonalWorkspaceError("选择的个人工程必须是目录。")
        if os.path.lexists(root / TEAM_REGISTRY):
            raise PersonalWorkspaceError(
                "团队受管工作空间请在原团队名册中核对工程技术栈，不通过个人工作区入口覆盖。"
            )
        slot = personal_state_root(root)
    except OSError as error:
        raise PersonalWorkspaceError(f"无法核验个人工程目录：{error}") from error
    if slot is None:
        raise PersonalWorkspaceError("请先显式打开并绑定该个人工程，再确认技术栈。")

    existing_type = read_personal_business_type(slot)
    if existing_type:
        raise PersonalWorkspaceError(
            f"此工程已登记受控业务类型 {existing_type}，不能再确认技术栈 {normalized}。"
        )

    _check_stack_anchor_compatibility(root, normalized)

    existing = read_personal_stack(slot)
    if existing == normalized:
        return normalized
    if existing:
        raise PersonalWorkspaceError(
            f"此工程已确认技术栈 {existing}，不能直接覆盖为 {normalized}。"
        )

    try:
        destination = require_safe_workspace_path(
            slot, slot / _STACK_BINDING.parent, label="技术栈登记"
        )
        if not os.path.lexists(destination):
            with tempfile.TemporaryDirectory(prefix=".stack-", dir=slot) as temporary:
                staged = Path(temporary) / destination.name
                staged.mkdir(mode=0o700)
                _write_stack(staged, slot.name, normalized)
                try:
                    staged.rename(destination)
                except OSError:
                    if not os.path.lexists(destination):
                        raise
    except (OSError, ValueError, ControlRootGuardError) as error:
        raise PersonalWorkspaceError(f"无法保存技术栈确认登记：{error}") from error

    if read_personal_stack(slot) != normalized:
        raise PersonalWorkspaceError("技术栈确认记录在保存后改变，请重新核对原工程。")
    return normalized


def is_plain_personal_workspace(workspace_root: str | Path) -> bool:
    """True only for an explicitly bound, standalone folder without any enclosing Git marker."""
    return personal_state_root(workspace_root) is not None and not has_git_boundary(workspace_root)
