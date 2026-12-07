"""Identify the one checkout explicitly opened by a person when it has no team project list."""

from __future__ import annotations

import os
from pathlib import Path

from auto_pm.contracts.workspace_context import WorkspaceProjectMapping
from auto_pm.infrastructure.control_root_guard import clean_git_environment
from auto_pm.infrastructure.git_timeout import run_git_bounded_text
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError, personal_state_root

REGISTRY = Path("SYS-2026-001_WorkspaceGovernance", "workspace_registry.json")


def require_not_deleted_team_registry(root: Path) -> None:
    """Refuse personal fallback when a governed repository deleted its committed team registry."""
    if os.path.lexists(root / REGISTRY) or not (root / ".git").exists():
        return
    history = run_git_bounded_text(
        ["git", "-C", str(root), "rev-list", "-1", "--all", "--reflog", "--", REGISTRY.as_posix()],
        default_timeout=15.0, error_cls=PersonalWorkspaceError, where=root,
        env=clean_git_environment(), capture_output=True, check=False,
    )
    if history.returncode or history.stderr.strip():
        raise PersonalWorkspaceError("无法核验此工程原有的项目登记，请先恢复登记记录。")
    if history.stdout.strip():
        raise PersonalWorkspaceError("此工程原有的项目登记已缺失，请先恢复原项目清单。")


def personal_project_mapping(root: Path) -> WorkspaceProjectMapping | None:
    """A personal binding identifies exactly its checkout. A team registry always takes precedence."""
    if os.path.lexists(root / REGISTRY):
        return None
    state = personal_state_root(root)
    if state is None:
        return None
    # Deleting a governed project's list must never turn it into an unrelated personal project.
    require_not_deleted_team_registry(root)
    return WorkspaceProjectMapping(
        project_id=f"LOCAL-{state.name[:16].upper()}", project_root=".", development_root="."
    )
