"""Synthetic checks for the three consumers of the current spec registry."""

import json
import subprocess
from pathlib import Path

import pytest

from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.project_fact_service import ProjectFactError, ProjectFactService
from auto_pm.application.core.role_pack_service import RolePackService
from auto_pm.contracts.pm_facade import PmIntent
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore

SESSION = "## Spec Snapshot\n| 规范编号 | 版本 |\n| --- | --- |\n| PY-101 | 1.0 |\n"


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    profile = tmp_path / "合成 用户"
    monkeypatch.setattr(Path, "home", lambda: profile)
    for variable in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(variable, str(profile))


def shared_library(tmp_path):
    library = tmp_path / "共用 规范"
    library.mkdir()
    specs = {}
    for domain, spec_id in (("python", "PY-101"), ("plc", "PLC-101")):
        name = spec_id + ".md"
        specs[spec_id] = {"domain": domain, "lifecycle": "active", "canonical_path": name, "version": "2.0"}
        (library / name).write_text(f"---\nspec_id: {spec_id}\nversion: '2.0'\n---\n合成规则。\n", encoding="utf-8")
    (library / "spec_registry.json").write_text(json.dumps({"specs": specs}), encoding="utf-8")
    bind_spec_vault(library)
    return library


def role_spec_findings(workspace):
    role = workspace / "roles" / "synthetic"
    role.mkdir(parents=True, exist_ok=True)
    (role / "role.json").write_text('{"id": "synthetic", "required_specs": ["PY-101"]}', encoding="utf-8")
    result = RolePackService(workspace_root=workspace).check()
    return [issue for issue in result.findings if issue.code == "RP-006"]


def test_two_workspaces_use_one_library_and_report_invalid_documents(tmp_path):
    library = shared_library(tmp_path)
    for name in ("工程 A", "工程 B"):
        workspace = tmp_path / name
        assert role_spec_findings(workspace) == []
        snapshot = ProjectFactService(str(workspace))._collect_spec_snapshot(SESSION)
        assert Path(snapshot.registry.path) == library / "spec_registry.json"
        assert snapshot.drifts[0].project_version == "1.0"
        assert snapshot.drifts[0].registry_version == "2.0"
        sources = PmFacadeService(workspace)._effective_spec_sources(frozenset({"python"}))
        assert sources == (("PY-101", str(library / "PY-101.md"), "2.0"),)

    (library / "PY-101.md").write_text("---\nspec_id: PY-101\nversion: '1.4'\n---\n合成规则。\n", encoding="utf-8")
    workspace = tmp_path / "工程 A"
    issue, = role_spec_findings(workspace)
    assert issue.level == "FAIL" and "1.4" in issue.message and "PY-101" in issue.message
    with pytest.raises(ProjectFactError, match=r"PY-101.*2.0.*1.4"):
        ProjectFactService(str(workspace))._collect_spec_snapshot(SESSION)
    with pytest.raises(PmFacadeError, match=r"PY-101.*2.0.*1.4"):
        PmFacadeService(workspace)._effective_spec_sources()


def test_unconfigured_readers_and_an_existing_draft_when_library_is_offline(tmp_path):
    workspace = tmp_path / "合成工程"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    issue, = role_spec_findings(workspace)
    assert issue.level == "UNVERIFIED" and "PY-101" in issue.message
    with pytest.raises(ProjectFactError, match="spec_registry.json"):
        ProjectFactService(str(workspace))._collect_spec_snapshot(SESSION)

    store = ContinuityStore(workspace)
    store.initialize("2026-01-01T00:00:00Z", "1.0")
    service = PmFacadeService(workspace, store=store)
    intent = PmIntent(subject_project_id="TEST-001", objective="合成任务", acceptance_criteria=("合成验收",), request_id="draft-A")
    with pytest.raises(PmFacadeError, match="spec_registry.json"):
        service.bind_planning_draft_specs(intent)
    library = shared_library(tmp_path)
    bound = service.bind_planning_draft_specs(intent)
    assert {item[0] for item in bound} == {"PY-101", "PLC-101"}
    library.rename(tmp_path / "库已离线")
    assert service.bind_planning_draft_specs(intent) == bound
    with pytest.raises(PmFacadeError, match="spec_registry.json"):
        service.bind_planning_draft_specs(intent.model_copy(update={"request_id": "draft-B"}))
