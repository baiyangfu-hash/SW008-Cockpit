from __future__ import annotations

import json
from pathlib import Path

import pytest

from auto_pm.application.core.pm_cockpit_service import PmCockpitError, PmCockpitService


def test_unregistered_project_is_visible_for_browsing_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "用户数据"
    monkeypatch.setenv("LOCALAPPDATA", str(data))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    workspace = tmp_path / "普通工程"
    project = workspace / "设备 甲"
    project.mkdir(parents=True)
    metadata = project / ".copier-answers.yml"
    metadata.write_text(
        json.dumps({"project_id": "SW-2099-901", "project_name": "合成设备", "stack": "python"}),
        encoding="utf-8",
    )

    cockpit = PmCockpitService(workspace)
    card, = cockpit.snapshot().projects
    assert (card.project_id, card.project_name) == ("SW-2099-901", "合成设备")
    assert card.user_action.value == "NONE"
    assert cockpit.evidence(card.project_id).project_id == card.project_id
    with pytest.raises(PmCockpitError, match="清单"):
        cockpit.require_registered_project(card.project_id)
    assert not data.exists()
    assert set(workspace.rglob("*")) == {project, metadata}

    # An invalid governance registry still needs attention before displaying governed data.
    registry = workspace / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text("{}", encoding="utf-8")
    snapshot = cockpit.snapshot()
    assert not snapshot.projects
    assert any("清单格式无效" in notice for notice in snapshot.notices)
