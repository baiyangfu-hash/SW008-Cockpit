"""Store the professional workbench's pause preference for one user and workspace."""

import stat
from pathlib import Path

from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.workspace_data import workspace_data_root


def pause_preference(workspace: Path) -> Path:
    marker = workspace_data_root(workspace) / "management-paused"
    try:
        return require_safe_workspace_path(marker.anchor, marker, label="暂停管理设置")
    except ControlRootGuardError as error:
        raise ValueError(str(error)) from error


def management_paused(workspace: Path) -> bool:
    marker = pause_preference(workspace)
    try:
        info = marker.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size:
        raise ValueError(f"暂停管理设置不是独立的空文件，请检查：{marker}")
    return True


def set_management_paused(workspace: Path, paused: bool) -> None:
    marker = pause_preference(workspace)
    if not workspace.is_dir():
        raise ValueError(f"工作空间目录不存在：{workspace}")
    if paused:
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            with marker.open("xb"):
                pass
        except FileExistsError:
            management_paused(workspace)
    elif management_paused(workspace):
        marker.unlink(missing_ok=True)
