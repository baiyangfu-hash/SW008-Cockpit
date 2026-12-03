"""Local paths for a personal project's change documents, independent of approval policy."""

import hashlib
from pathlib import Path

from auto_pm.contracts.project_id import is_project_id
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.personal_workspace import personal_state_root


def personal_project_cabinet(state: Path, project_id: str) -> Path:
    if not is_project_id(project_id):
        raise ValueError("个人变更记录需要有效的项目编号")
    return require_safe_workspace_path(state, state / "planning" / project_id, label="个人变更记录")


def planning_record_path(workspace: str | Path, *relative: str) -> Path:
    """Locate local evidence for a planning Run without changing the authority used to collect it."""
    state = personal_state_root(workspace)
    if state is None:
        return Path(workspace).joinpath(*relative)
    return require_safe_workspace_path(state, state.joinpath(*relative), label="个人任务记录")


def microtask_repository_path(workspace: str | Path, operation_id: str) -> Path:
    directory = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:24]
    return planning_record_path(workspace, ".auto-pm", "microtasks", directory)
