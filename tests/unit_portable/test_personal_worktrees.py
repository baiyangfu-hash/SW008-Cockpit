"""Managed workstations belong to the user's checkout binding, with normal Git authority."""

import subprocess
from pathlib import Path

import pytest

from auto_pm.application.core.agent_worktree_service import AgentWorktreeService
from auto_pm.application.core.worktree_policy_service import WorktreePolicyService
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    require_governed_worktree,
)
from auto_pm.infrastructure.personal_workspace import (
    personal_state_root,
    register_personal_workspace,
)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, encoding="utf-8",
    ).stdout.strip()


def test_private_station_reuses_ledger_and_keeps_checkout_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("XDG_DATA_HOME", "LOCALAPPDATA", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    root = tmp_path / "同名 工程"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=x@example.invalid", "commit", "-q", "--allow-empty", "-m", "start")
    slot = register_personal_workspace(root)
    worktrees = WorktreePolicyService(root)
    plan = worktrees.select(run_id="RUN-local-001", allow_branch_creation=True, force_isolation=True)
    assert plan.worktree_path.parent == slot / ".auto-pm" / "worktrees"
    worktrees.materialize(plan)
    assert require_governed_worktree(root, plan.worktree_path, expected_head=plan.git_head) == plan.worktree_path
    assert personal_state_root(plan.worktree_path) == slot
    stations = AgentWorktreeService(root)
    assert stations.stations_dir == plan.worktree_path.parent
    with pytest.raises(ControlRootGuardError):
        require_governed_worktree(root, plan.worktree_path, expected_head="0" * 40)
    other = tmp_path / "other-worktree"
    git(root, "worktree", "add", "--detach", str(other), "HEAD")
    with pytest.raises(ControlRootGuardError):
        require_governed_worktree(root, other)
    assert require_governed_worktree(root, other, allow_external_linked=True) == other
    assert not (root / ".auto-pm").exists()
    assert not git(root, "status", "--porcelain", "--untracked-files=all", "--ignored")


def test_unregistered_team_keeps_its_existing_station_location(tmp_path: Path) -> None:
    root = tmp_path / "team"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=x@example.invalid", "commit", "-q", "--allow-empty", "-m", "start")
    policy = WorktreePolicyService(root)
    plan = policy.select(run_id="RUN-team-001", allow_branch_creation=True, force_isolation=True)
    assert plan.worktree_path.parent == root / ".auto-pm" / "worktrees"
    policy.materialize(plan)
    assert require_governed_worktree(root, plan.worktree_path) == plan.worktree_path


def test_professional_workbench_keeps_index_private_and_only_repairs_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from auto_pm.infrastructure.db.connection import DatabaseManager
    from auto_pm.ui.ledger_self_heal import heal_project_ledgers

    for key in ("XDG_DATA_HOME", "LOCALAPPDATA", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    root = tmp_path / "工程"
    root.mkdir()
    slot = register_personal_workspace(root)
    manager = DatabaseManager(str(root))
    manager.init_schema()
    manager.close()
    assert (slot / ".auto-pm" / "index.db").is_file()
    repair = Mock()
    heal_project_ledgers(str(root), [SimpleNamespace(path=str(root), project_id="LOCAL-1")], repair, "启动")
    repair.auto_fix.assert_not_called()
    assert not list(root.iterdir())
