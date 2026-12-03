"""The selected checkout has one identity in both interfaces, without adding a team registry."""

import subprocess
from pathlib import Path

import pytest

from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.workspace_context_service import WorkspaceContextError, WorkspaceContextService
from auto_pm.domain.change.decision_service import DecisionService, DecisionValidationError
from auto_pm.infrastructure.personal_workspace import register_personal_workspace


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_private_card_identity_uses_explicitly_selected_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "account"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    root = tmp_path / "甲 工程"
    root.mkdir()
    git(root, "init")
    state = register_personal_workspace(root)
    cockpit = PmCockpitService(root)
    card, = cockpit.snapshot().projects
    assert card.project_name == root.name
    assert ProjectService(str(root)).list_projects()[0].project_id == card.project_id
    service = WorkspaceContextService(str(root))
    context = service.resolve(project_id=card.project_id, start_path=root)
    assert context.subject_project_id == card.project_id
    assert context.subject.name == root.name
    assert context.control_root == str(root)
    assert context.read_set[0].path == str(state / "identity.json")
    assert service.registered_project_ids() == (card.project_id,)
    with pytest.raises(WorkspaceContextError):
        service.resolve(project_id="OTHER-PROJECT", start_path=root)
    assert not (root / REGISTRY).exists()
    with pytest.raises(DecisionValidationError):
        DecisionService(root)._registered_project_root(card.project_id)


def test_removing_team_registry_does_not_expose_personal_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "account"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "account"))
    root = tmp_path / "clone"
    root.mkdir()
    git(root, "init")
    data = root / REGISTRY
    data.parent.mkdir()
    data.write_text('{"schema_version":"workspace-registry.v1","projects":[]}', encoding="utf-8")
    git(root, "add", "--", REGISTRY.as_posix())
    git(root, "-c", "user.name=Test", "-c", "user.email=synthetic@example.invalid", "commit", "-m", "Registry")
    register_personal_workspace(root)
    data.unlink()
    with pytest.raises(WorkspaceContextError, match="登记"):
        WorkspaceContextService(str(root)).resolve(start_path=root)
    assert PmCockpitService(root).snapshot().projects == ()
