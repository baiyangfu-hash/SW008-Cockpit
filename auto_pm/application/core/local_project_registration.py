"""Account-local membership for ordinary folders explicitly selected in the daily cockpit."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.project_scanner import ProjectScanner, unfindable_project_folder
from auto_pm.contracts.project_id import is_project_id
from auto_pm.contracts.workspace_context import WorkspaceProjectMapping
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    checkout_identity,
    has_git_boundary,
    personal_state_root,
    register_personal_workspace,
    require_no_legacy_ledger,
)


def local_registration_available(root: Path) -> bool:
    return root.is_dir() and not has_git_boundary(root) and not any(
        os.path.lexists(directory / REGISTRY) for directory in (root, *root.parents)
    )


def local_registration_evidence(slot: Path, project_id: str) -> Path:
    if not is_project_id(project_id):
        raise PersonalWorkspaceError("本地工程编号无效。")
    return require_safe_workspace_path(slot, slot / "local-projects" / project_id / "registration.json", label="本地登记")


def _folder(root: Path, selected: Path) -> Path:
    target = require_safe_workspace_path(root, selected, label="登记工程目录")
    if not target.is_dir() or any(unfindable_project_folder(part) for part in target.relative_to(root).parts):
        raise PersonalWorkspaceError("请选择工作空间内已有的工程目录。")
    if not local_registration_available(target):
        raise PersonalWorkspaceError("此目录属于 Git 或团队登记的工作空间，请从原治理工作空间打开。")
    for parent in (target, *target.parents):
        require_no_legacy_ledger(parent)
        if parent == root:
            break
    return target


def _registration(slot: Path, project_id: str) -> dict:
    record = local_registration_evidence(slot, project_id)
    if not record.exists():
        raise PersonalWorkspaceError(f"工作空间未登记工程 {project_id}。")
    st = record.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 16_384:
        raise PersonalWorkspaceError("本地工程登记文件异常。")
    data = json.loads(record.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict) or data.get("schema") != 1
        or data.get("studio") != slot.name or data.get("project_id") != project_id
    ):
        raise PersonalWorkspaceError("本地登记与所选工程或工作空间不符。")
    path = data.get("path")
    if not isinstance(path, str) or path in ("", ".") or Path(path).is_absolute() or ".." in Path(path).parts:
        raise PersonalWorkspaceError("本地登记路径无效。")
    return data


def _project_anchor(root: Path, project: Path):
    for anchor in (project / ".copier-answers.yml", project / ".plc.json", *project.glob("PM_SESSION_*.md")):
        require_safe_workspace_path(project, anchor, label="工程身份文件")
    return ProjectScanner(str(root)).try_identify_project(str(project))


def read_local_project(root: Path, slot: Path, project_id: str) -> WorkspaceProjectMapping:
    data = _registration(slot, project_id)
    path = data["path"]
    project = _folder(root, root / path)
    if data.get("identity") != checkout_identity(project):
        raise PersonalWorkspaceError("登记后的工程目录已被替换；已保留原记录。")
    known = _project_anchor(root, project)
    expected_id = known.project_id if known else f"LOCAL-{data['identity'][:16].upper()}"
    if project_id != expected_id or data.get("anchor_id") != (known.project_id if known else None):
        raise PersonalWorkspaceError("登记后的工程编号已改变；请核实原项目。")
    return WorkspaceProjectMapping(project_id=project_id, project_root=path, development_root=path)


def _local_ids(slot: Path) -> tuple[str, ...]:
    directory = require_safe_workspace_path(slot, slot / "local-projects", label="本地工程名册")
    if not directory.exists():
        return ()
    return tuple(sorted(entry.name for entry in directory.iterdir() if not entry.name.startswith(".")))


def local_member_for_path(root: Path, slot: Path, folder: Path) -> WorkspaceProjectMapping | None:
    """Use only a stored path to find a candidate; verify its current filesystem identity before use."""
    for project_id in _local_ids(slot):
        path = root / _registration(slot, project_id)["path"]
        if folder.is_relative_to(path):
            return read_local_project(root, slot, project_id)
    return None


def local_children(root: Path, slot: Path, notices: list[str] | None = None) -> tuple[WorkspaceProjectMapping, ...]:
    mappings = []
    for project_id in _local_ids(slot):
        try:
            mappings.append(read_local_project(root, slot, project_id))
        except (OSError, RuntimeError, ValueError) as error:
            if notices is None:
                raise
            notices.append(f"本地工程 {project_id}：{error}")
    return tuple(mappings)


def register_local_folder(root: Path, selected: Path) -> WorkspaceProjectMapping:
    """Save one immutable binding outside the project; never create a team registry or approval."""
    from auto_pm.application.core.studio_state_service import (
        local_registration_change,
        require_owner_session,
    )

    require_owner_session()
    root = root.resolve(strict=True)
    project = _folder(root, selected)
    if project == root:
        slot = register_personal_workspace(root)
        return WorkspaceProjectMapping(project_id=f"LOCAL-{slot.name[:16].upper()}", project_root=".", development_root=".")
    # Refuse registering through another active studio; its existing private work remains at the original root.
    parents = [parent for parent in (project, *project.parents) if parent.is_relative_to(root) and parent != root]
    if any(personal_state_root(parent) is not None for parent in parents):
        raise PersonalWorkspaceError("此目录已有独立个人账本，请从该工程的原工作空间打开。")
    identity = checkout_identity(project)
    known = _project_anchor(root, project)
    project_id = known.project_id if known else f"LOCAL-{identity[:16].upper()}"
    slot = register_personal_workspace(root)
    with local_registration_change(root):
        return _publish_registration(root, project, project_id, identity, known.project_id if known else None, slot)


def _publish_registration(root: Path, project: Path, project_id: str, identity: str,
                          anchor_id: str | None, slot: Path) -> WorkspaceProjectMapping:
    for registered_id in _local_ids(slot):
        if registered_id != project_id:
            registered = root / _registration(slot, registered_id)["path"]
            if project.is_relative_to(registered) or registered.is_relative_to(project):
                raise PersonalWorkspaceError(f"所选范围与已登记工程 {registered_id} 重叠，请核对原目录。")
    if project_id == f"LOCAL-{slot.name[:16].upper()}":
        raise PersonalWorkspaceError("工程编号与工作空间根重复。")
    destination = local_registration_evidence(slot, project_id)
    relative = project.relative_to(root).as_posix()
    content = dict(schema=1, studio=slot.name, project_id=project_id, path=relative,
                   identity=identity, anchor_id=anchor_id)
    directory = destination.parent.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    if not destination.parent.exists():
        # Publish a non-empty directory atomically; concurrent registrations cannot overwrite an existing one.
        with tempfile.TemporaryDirectory(prefix=".register-", dir=directory) as temporary:
            stage = Path(temporary) / "project"
            stage.mkdir(mode=0o700)
            (stage / destination.name).write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
            try:
                stage.rename(destination.parent)
            except OSError:
                if not destination.parent.is_dir():
                    raise
    result = read_local_project(root, slot, project_id)
    if result.project_root != relative:
        raise PersonalWorkspaceError(f"工作空间中已有同号工程 {project_id}，请核对登记目录。")
    return result
