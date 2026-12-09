"""Owner-confirmed binding recovery for portable personal projects."""

from __future__ import annotations

import os
from pathlib import Path

from auto_pm.application.core.personal_project import REGISTRY, require_not_deleted_team_registry
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.infrastructure.personal_workspace import (
    GitRebindPlan,
    PersonalWorkspaceError,
    apply_git_rebind,
    preview_git_rebind,
)


def preview_git_recovery(folder: Path) -> GitRebindPlan:
    plan = preview_git_rebind(folder)
    if any(os.path.lexists(parent / REGISTRY) for parent in (plan.root, *plan.root.parents)):
        raise PersonalWorkspaceError("发现团队工程名册，请先核对原治理工程。")
    require_not_deleted_team_registry(plan.root)
    members = plan.slot / "local-projects"
    if members.is_dir() and any(not entry.name.startswith(".") for entry in members.iterdir()):
        raise PersonalWorkspaceError("原工作空间还有独立登记的子工程。请保留原记录，先核对子工程的 Git 边界。")
    return plan


def recover_git_binding(plan: GitRebindPlan) -> Path:
    require_owner_session()
    if preview_git_recovery(plan.root) != plan:
        raise PersonalWorkspaceError("预览后工程或 Git 身份改变，请重新核对。")
    return apply_git_rebind(plan)
