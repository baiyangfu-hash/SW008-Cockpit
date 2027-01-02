"""Owner-confirmed binding recovery for portable personal projects."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from auto_pm.application.core.local_project_registration import active_local_ids
from auto_pm.application.core.personal_project import REGISTRY, require_not_deleted_team_registry
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.infrastructure import native_registry, personal_workspace
from auto_pm.infrastructure.control_root_guard import (
    clean_git_environment,
    require_control_root,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded_text
from auto_pm.infrastructure.personal_workspace import (
    GitRebindPlan,
    PersonalWorkspaceError,
    apply_git_rebind,
    checkout_identity,
    personal_state_root,
    preview_git_rebind,
)


def _check_conversion_boundary(root: Path, slot: Path) -> None:
    if any(os.path.lexists(parent / REGISTRY) for parent in (root, *root.parents)):
        raise PersonalWorkspaceError("发现团队工程名册，请先核对原治理工程。")
    if personal_workspace.has_git_boundary(root.parent):
        raise PersonalWorkspaceError("此工程位于另一个 Git 仓库内，请先核对原治理边界。")
    require_not_deleted_team_registry(root)
    if active_local_ids(slot):
        raise PersonalWorkspaceError("原工作空间还有独立登记的子工程。请保留原记录，先核对子工程的 Git 边界。")


def preview_git_recovery(folder: Path, *, direct_slot: Path | None = None) -> GitRebindPlan:
    plan = (preview_git_rebind(folder) if direct_slot is None
            else personal_workspace.verify_detached_git_slot(folder, direct_slot))
    _check_conversion_boundary(plan.root, plan.slot)
    if plan.detached and personal_workspace.enclosing_personal_workspace(plan.root) is not None:
        raise PersonalWorkspaceError("此目录属于原工作空间，请在原窗口核对子登记。")
    return plan


def recover_git_binding(plan: GitRebindPlan) -> Path:
    require_owner_session()
    if preview_git_recovery(plan.root) != plan:
        raise PersonalWorkspaceError("预览后工程或 Git 身份改变，请重新核对。")
    return apply_git_rebind(plan)


@dataclass(frozen=True)
class GitConversionPlan:
    binding: GitRebindPlan
    action: str


def preview_git_conversion(folder: Path) -> GitConversionPlan:
    if not folder.is_absolute():
        raise PersonalWorkspaceError("请选择工程的绝对路径。")
    root = require_safe_workspace_path(Path(folder.anchor), folder, label="原工程目录")
    if not os.path.lexists(root / ".git"):
        native_registry.require_initial_source(root)
    try:
        slot = personal_state_root(root)
    except PersonalWorkspaceError:
        binding = preview_git_recovery(root)
        if binding.detached:
            raise PersonalWorkspaceError("请先在工程中心恢复原登记，再确认重新接管。")
        return GitConversionPlan(binding, "recover")
    if slot is None:
        raise PersonalWorkspaceError("请先接管此工程。")
    _check_conversion_boundary(root, slot)
    binding = GitRebindPlan(root, slot, checkout_identity(root))
    if personal_workspace.has_git_boundary(root):
        require_control_root(root)
        return GitConversionPlan(binding, "bind")
    return GitConversionPlan(binding, "initialize")


def convert_git_binding(plan: GitConversionPlan) -> Path:
    require_owner_session()
    binding = plan.binding
    if preview_git_conversion(binding.root) != plan:
        raise PersonalWorkspaceError("工程或 Git 身份在预览后改变，请重新预览。")
    if plan.action == "recover":
        return recover_git_binding(binding)
    if plan.action == "bind":
        return apply_git_rebind(binding, already_bound=True)

    root = binding.root
    try:
        # Build a complete, empty Git directory beside its intended destination.
        # An interruption while staging never leaves a partial .git in the project.
        with tempfile.TemporaryDirectory(prefix=".sw008-git-", dir=root) as staging:
            result = run_git_bounded_text(
                ["git", "init", "--quiet", "--template=", "--initial-branch=main", staging],
                default_timeout=30.0, error_cls=PersonalWorkspaceError,
                where=root, capture_output=True, env=clean_git_environment(),
            )
            if result.returncode or result.stderr.strip():
                raise PersonalWorkspaceError("本地 Git 初始化未完成，请核对 Git 安装后重试。")
            if preview_git_conversion(root) != plan:
                raise PersonalWorkspaceError("工程或 Git 边界在初始化期间改变，请重新预览。")
            initial = Path(staging) / ".git"
            native_registry.stage_initial_layout(root, initial)
            initial.rename(root / ".git")
    except OSError as error:
        raise PersonalWorkspaceError("本地 Git 尚未确认，请重新预览工程边界后重试。") from error
    try:
        recovery = preview_git_recovery(root)
        if recovery.slot != binding.slot:
            raise PersonalWorkspaceError("初始化后原工程身份改变。")
        slot = recover_git_binding(recovery)
    except (OSError, RuntimeError, ValueError) as error:
        raise PersonalWorkspaceError("已初始化本地 Git，尚未确认原绑定。请在工程中心预览恢复原绑定。") from error
    native_registry.finish_initial_layout(root, slot)
    return slot
