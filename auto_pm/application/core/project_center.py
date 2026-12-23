"""Read and manage the personal registrations used by the portable cockpit."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.local_project_registration import (
    ChildGitRecovery,
    detach_local_child,
    local_child_git_identity,
    preview_child_git_recovery,
    registered_local_children,
)
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.project_git_conversion import preview_git_recovery
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.domain.spec.core.vault import SpecVaultError, resolve_spec_vault
from auto_pm.infrastructure.control_root_guard import (
    clean_git_environment,
    require_control_root,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded_text
from auto_pm.infrastructure.personal_workspace import (
    GitRebindPlan,
    PersonalWorkspaceError,
    archive_personal_root,
    checkout_identity,
    detach_personal_root,
    enclosing_personal_workspace,
    personal_root_archived,
    personal_state_root,
    rebound_git_identity,
    registered_personal_roots,
    require_no_legacy_ledger,
    restore_personal_listing,
)


@dataclass(frozen=True)
class CenterProject:
    root: Path
    folder: Path
    slot: Path
    project_id: str
    status: str
    team_project: bool = False
    kind: str = ""

    @property
    def archived(self) -> bool:
        return not self.team_project and self.folder == self.root and personal_root_archived(self.slot)

    def detached_recovery(self) -> tuple[GitRebindPlan | ChildGitRecovery, bool] | None:
        """Verify the original registration and current Git, even if a binding was stored."""
        if self.folder == self.root:
            recorded = rebound_git_identity(self.slot)
            if not recorded:
                try:
                    original_slot = personal_state_root(self.folder, include_detached=True)
                except PersonalWorkspaceError:
                    pass  # An in-place Git change needs the stronger original-directory proof below.
                else:
                    if original_slot == self.slot:
                        return None  # Originally registered with Git; ordinary reattachment is sufficient.
            # A Git-first registration keeps the Git slot, not the pre-Git directory slot.
            direct = self.slot if recorded and self.slot.name == recorded[:24] else None
            plan = preview_git_recovery(self.folder, direct_slot=direct)
            if direct is not None and recorded != plan.git_identity:
                raise PersonalWorkspaceError("受管 Git 身份已改变，请重新核对原登记。")
            if plan.slot == self.slot and plan.project_id == self.project_id and plan.detached:
                return plan, recorded == plan.git_identity
        elif personal_state_root(self.root) == self.slot:
            child = preview_child_git_recovery(self.root, self.project_id)
            if child.folder == self.folder and child.detached:
                return child, local_child_git_identity(self.slot, self.project_id) == child.git_identity
        raise PersonalWorkspaceError("原登记已改变，请重新打开工程中心。")

    @property
    def recovery_state(self) -> str:
        if self.status != "已解除接管" or self.team_project:
            return ""
        try:
            if not os.path.lexists(self.folder / ".git"):
                recorded = (rebound_git_identity(self.slot) if self.folder == self.root
                            else local_child_git_identity(self.slot, self.project_id))
                return "原绑定不可用" if recorded else ""
            recovery = self.detached_recovery()
        except (OSError, RuntimeError, ValueError):
            return "原绑定不可用"
        if recovery is None:
            return ""
        return "绑定已恢复，仍未接管" if recovery[1] else "原登记待恢复"

    @property
    def display_status(self) -> str:
        return self.recovery_state or self.status

    @property
    def git_status(self) -> str:
        if self.team_project:
            return "团队工作空间 · 由原名册管理"
        if not os.path.lexists(self.folder / ".git"):
            return "无本地 Git"
        if self.status == "已接管" and self.folder == self.root and rebound_git_identity(self.slot):
            return "已有 Git · 已受管"
        if self.status == "已接管" and self.folder != self.root and local_child_git_identity(self.slot, self.project_id):
            return "已有 Git · 子登记已恢复，可从原工作空间只读续办"
        return "已有 Git · 尚未纳入受管"


def center_projects(*, include_archived: bool = False) -> tuple[CenterProject, ...]:
    rows = []
    for root, slot, status in registered_personal_roots(include_archived=include_archived):
        pid = f"LOCAL-{slot.name[:16].upper()}"
        rows.append(CenterProject(root, root, slot, pid, status))
        if status == "已接管" and (root / REGISTRY).is_file():
            try:
                for mapping in WorkspaceContextService(str(root)).active_project_mappings():
                    rows.append(CenterProject(root, root / mapping.project_root, slot, mapping.project_id,
                                              "已接管", team_project=True, kind=mapping.kind))
            except (OSError, RuntimeError, ValueError):
                pass
        elif status == "已接管":
            rows.extend(CenterProject(root, folder, slot, child_id, state)
                        for child_id, folder, state in registered_local_children(root, slot))
    return tuple(sorted(rows, key=lambda item: (str(item.root), item.folder != item.root, str(item.folder), item.project_id)))


def center_project_for_path(folder: Path) -> CenterProject | None:
    if not folder.is_absolute():
        return None
    canonical = require_safe_workspace_path(Path(folder.anchor), folder, label="工程目录")
    matches = [row for row in center_projects(include_archived=True) if row.folder == canonical]
    recoverable = [row for row in matches if not row.team_project
                   and (row.archived or row.status in {"已解除接管", "子登记不可用"})]
    if recoverable and len(matches) > 1:
        raise PersonalWorkspaceError("此路径存在多份原登记，请核对原记录。")
    return recoverable[0] if recoverable else None


def restore_project_listing(project: CenterProject) -> None:
    require_owner_session()
    if not project.archived or center_project_for_path(project.folder) != project:
        raise PersonalWorkspaceError("所选工程登记已改变，请重新打开工程中心。")
    restore_personal_listing(project.root, project.slot)


@dataclass(frozen=True)
class TakeoverPreview:
    folder: Path
    identity: str
    detected_id: str
    name: str
    stack: str
    vault_status: str
    resumes: bool
    vault_source: tuple[str, ...] = ()
    registration: Path | None = None


def preview_takeover(folder: Path) -> TakeoverPreview:
    if not folder.is_absolute() or not folder.is_dir():
        raise PersonalWorkspaceError("请选择已有工程的绝对目录。")
    root = require_safe_workspace_path(Path(folder.anchor), folder, label="工程目录")
    require_no_legacy_ledger(root)
    owner = enclosing_personal_workspace(root)
    if owner is not None:
        raise PersonalWorkspaceError(f"此目录属于已接管工作空间，请在原窗口登记子工程：{owner}")
    with os.scandir(root) as items:
        next(items, None)
    project = ProjectScanner(str(root)).try_identify_project(str(root))
    try:
        vault = resolve_spec_vault(root)
        vault_status = vault.status()
        vault_source: tuple[str, ...] = (str(vault.root), str(vault.bound))
        if vault_status == "ready":
            entry = vault.registry_path.stat()
            vault_source += (str(entry.st_dev), str(entry.st_ino), str(entry.st_mtime_ns), str(entry.st_size))
    except SpecVaultError:
        vault_status = "unreadable"
        vault_source = ()
    binding = personal_state_root(root, include_detached=True)
    resumes = binding is not None and any(
        item.slot == binding and item.folder == root and item.status == "已解除接管"
        for item in center_projects(include_archived=True)
    )
    return TakeoverPreview(
        root, checkout_identity(root), project.project_id if project else "",
        project.name if project else root.name, project.stack if project else "unknown",
        vault_status, resumes, vault_source, binding,
    )


def detach_impact(project: CenterProject) -> str:
    candidates = (
        tuple(item for item in center_projects() if item.slot == project.slot and item.status == "已接管")
        if project.folder == project.root else (project,)
    )
    open_orders = workstations = 0
    if not candidates:
        return "当前绑定无法核验，无法确认是否有在办单或工位。"
    try:
        service = AgentOnboardService(project.root)
        for candidate in candidates:
            report = service.onboard(project_id=candidate.project_id)
            if report["conflicts"]:
                return "当前账本或工程状态无法核验，无法确认是否有在办单或工位。"
            orders = report["orders"]
            open_orders += sum(len(orders[name]) for name in (
                "pending_scope_cards", "active_missions", "waiting_missions",
                "acceptance_pending_missions", "parked_missions",
            ))
            workstations += sum(bool(item["workstation_path"]) for item in report["resume_pointers"]["missions"])
    except (OSError, RuntimeError, ValueError):
        return "当前绑定无法核验，无法确认是否有在办单或工位。"
    return f"在办或待办 {open_orders} 项，关联工位 {workstations} 个。解除后需从原绑定重新接管才能查看或续办。"


def detach_project(project: CenterProject) -> None:
    require_owner_session()
    if project.team_project or project not in center_projects() or project.status == "已解除接管":
        raise PersonalWorkspaceError("所选工程登记已改变，请重新打开工程中心。")
    if project.folder == project.root:
        detach_personal_root(project.root, project.slot)
    else:
        detach_local_child(project.slot, project.project_id, project.folder.relative_to(project.root))


def archive_project(project: CenterProject) -> None:
    require_owner_session()
    if (
        project.team_project
        or project.folder != project.root
        or project not in center_projects()
        or project.status == "已接管"
    ):
        raise PersonalWorkspaceError("仅可将已解除接管或原绑定不可用的个人工程登记移出列表。")
    archive_personal_root(project.root, project.slot)


NO_GIT = "未创建本地 Git 仓库，尚无基线提交"
NO_COMMIT = "已有本地 Git，当前分支尚无首次提交"
HAS_COMMIT = "已有基线提交（仅核验当前 HEAD，不代表任务已批准）"
UNVERIFIED = "本地 Git 或基线无法核验"


def baseline_status(root: Path) -> str:
    """Observe only the original control root. A failed lookup is not proof of an unborn branch."""
    try:
        try:
            (root / ".git").lstat()
        except FileNotFoundError:
            return NO_GIT if root.is_dir() else UNVERIFIED
        require_control_root(root)

        def read(*args: str) -> tuple[int, str]:
            result = run_git_bounded_text(
                ["git", "-C", str(root), *args], where=root, default_timeout=5,
                env={**clean_git_environment(), "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0",
                     "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"},
                error_cls=PersonalWorkspaceError, capture_output=True, check=False,
            )
            if result.stderr.strip():
                raise PersonalWorkspaceError("Git 基线检查有诊断")
            return result.returncode, result.stdout.strip()

        code, head = read("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        if code == 0 and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
            return HAS_COMMIT
        if code == 1 and not head:
            code, branch = read("symbolic-ref", "--quiet", "HEAD")
            if (code == 0 and branch.startswith("refs/heads/")
                    and read("show-ref", "--verify", "--quiet", branch) == (1, "")):
                return NO_COMMIT
    except (OSError, RuntimeError, ValueError):
        return UNVERIFIED
    return UNVERIFIED
