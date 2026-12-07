"""Local paths for a personal project's change documents, independent of approval policy."""

import base64
import hashlib
import os
from pathlib import Path, PurePath, PureWindowsPath

from auto_pm.contracts.project_id import is_project_id
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.personal_workspace import personal_state_root


def personal_project_cabinet(state: Path, project_id: str) -> Path:
    if not is_project_id(project_id):
        raise ValueError("个人变更记录需要有效的项目编号")
    return require_safe_workspace_path(state, state / "planning" / project_id, label="个人变更记录")


def change_ledger_directory(
    workspace: str | Path, project_id: str, project_path: str | Path, *, shared: bool = False
) -> Path:
    """Return the same private cabinet as planning, or the explicit/formal project ledger."""
    state = personal_state_root(workspace)
    if state is not None and not shared:
        return personal_project_cabinet(state, project_id)
    return Path(project_path)


def planning_record_path(workspace: str | Path, *relative: str) -> Path:
    """Locate local evidence for a planning Run without changing the authority used to collect it."""
    state = personal_state_root(workspace)
    if state is None:
        return Path(workspace).joinpath(*relative)
    return require_safe_workspace_path(state, state.joinpath(*relative), label="个人任务记录")


def _fits_microtask_discovery(path: PurePath) -> bool:
    """Git probes its object database while starting up, before Windows long-path config is available."""
    if not isinstance(path, PureWindowsPath):
        return True
    probes = (".git/objects/info/alternates", ".git/objects/pack/multi-pack-index")
    return all(len(str(path / probe).encode("utf-16-le")) // 2 < 260 for probe in probes)


def microtask_repository_path(
    workspace: str | Path, operation_id: str, *, recorded: str | None = None,
) -> Path:
    state = personal_state_root(workspace)
    base = state if state is not None else Path(workspace).resolve()
    digest = hashlib.sha256(operation_id.encode("utf-8")).digest()[:12]
    original = base / ".auto-pm" / "microtasks" / digest.hex()
    # Retain the same 96 bits of operation identity. Personal state already has a private directory.
    short = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    compact = (base if state is not None else base / ".auto-pm") / "m" / short
    if recorded is not None:
        selected = Path(recorded)
        if selected not in (original, compact):
            raise ValueError("微任务工位与原操作号或工作空间不符")
    elif os.path.lexists(original) or _fits_microtask_discovery(original):
        selected = original
    else:
        selected = compact
    if recorded is None and not os.path.lexists(selected) and not _fits_microtask_discovery(selected):
        raise ValueError("微任务仓库路径过长，Git 无法可靠读取原工位。请保留已有工位和账本。")
    return require_safe_workspace_path(base, selected, label="微任务工位")
