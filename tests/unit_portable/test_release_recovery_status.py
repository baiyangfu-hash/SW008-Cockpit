"""Release inspection only reports the identity it observed; ordinary status executes no launcher."""

import json
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_pm.application.core import release_deploy_check as check
from auto_pm.application.core import release_wiring
from auto_pm.application.core.release_ledger import DeployPlan, write_receipt
from auto_pm.ui.cli import release

PID = "SW-2026-008"
COMMIT = "a" * 40
NEW, OLD = "1.0.0-aaaaaaa", "1.0.0-bbbbbbb"


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def seed(root):
    base = root / check.CONTAINER
    for slot, name in (("active", NEW), ("previous", OLD)):
        write_json(base / f"{slot}_release.json", {"release_id": name})
        module = base / "releases" / name / "auto_pm" / "__init__.py"
        module.parent.mkdir(parents=True)
        module.write_text("", encoding="utf-8")
    write_json(base / "deployment_manifest.json", {"releases": {NEW: {"source_commit": COMMIT}, OLD: {}}})
    return base


def test_ordinary_status_executes_no_project_code(tmp_path):
    base = seed(tmp_path)
    marker = tmp_path / "executed.txt"
    source = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    (tmp_path / "main.py").write_text(source, encoding="utf-8")
    (base / "launcher").mkdir()
    (base / "launcher/bootstrap.py").write_text(source, encoding="utf-8")
    directory = tmp_path / ".auto-pm/reports" / f"{check.EVIDENCE_PREFIX}{NEW}"
    write_json(directory / "state.json", {"release": NEW, "commit": COMMIT})
    write_json(directory / "receipt.json", {"release": NEW})
    for probe in (False, True):
        info = check.status(tmp_path, probe=probe)
        assert info["configured_active"] == NEW and info["configured_previous"] == OLD
        assert info["runtime_identity"]["status"] == "unverified" and info["effective_release"] is None
        candidate, = info["candidates"]
        assert candidate["phase"] == "unverified" and not candidate["verified"]
        assert candidate["receipt_status"] == "unverified" and info["last_receipt"] == candidate["receipt"]
        assert candidate["rollback_target"] is None and candidate["backup"] is None
        assert not marker.exists()


def test_invalid_records_and_missing_launcher_are_reported(tmp_path):
    base = seed(tmp_path)
    write_json(base / "active_release.json", {"release_id": {}})
    write_json(base / "deployment_manifest.json", {"releases": 4})
    info = check.status(tmp_path, probe=True)
    assert info["configured_active"] is None and info["installed_releases"] == []
    assert info["runtime_identity"]["launcher_present"] is False
    assert "main.py" in info["next_step"] and "main.py" in info["runtime_identity"]["message"]
    assert info["consistency"]["status"] == "fail"


def seed_governed(root):
    base = seed(root)
    project = "SW-2026-008_Synthetic"
    write_json(root / project / ".copier-answers.yml", {"project_id": PID, "project_name": "Synthetic",
                                                        "stack": "python", "business_line": "SW"})
    write_json(root / "SYS-2026-001_WorkspaceGovernance/workspace_registry.json", {"projects": [{
        "project_id": PID, "project_root": project, "development_root": project, "runtime_root": check.CONTAINER.as_posix(),
    }]})
    load_path = (check.CONTAINER / "releases" / OLD / "auto_pm" / "__init__.py").as_posix()
    info = {"context": {"configured_release_id": NEW, "effective_release_id": OLD, "runtime_load_path": load_path,
                        "runtime_fallback_reason": "synthetic_fallback"}}
    (root / "main.py").write_text(f"print({json.dumps(info)!r})\n", encoding="utf-8")
    bootstrap = base / "launcher" / "bootstrap.py"
    bootstrap.parent.mkdir()
    bootstrap.write_text("# Synthetic launcher fixture\n", encoding="utf-8")
    for args in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "."],
                 ["-c", "user.name=Synthetic", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "synthetic"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    return bootstrap


def test_explicit_probe_confirms_observed_fallback_and_rejects_changed_launcher(tmp_path):
    bootstrap = seed_governed(tmp_path)
    ordinary = check.status(tmp_path)
    assert ordinary["effective_release"] is None and ordinary["runtime_identity"]["source"] == "current_process"
    probed = check.status(tmp_path, probe=True)
    assert probed["effective_release"] == OLD, probed
    assert probed["runtime_identity"]["status"] == "diverged"
    assert probed["runtime_identity"]["runtime_fallback_reason"] == "synthetic_fallback"
    bootstrap.write_text("# changed by a user\n", encoding="utf-8")
    refused = check.status(tmp_path, probe=True)
    assert refused["effective_release"] is None and "HEAD" in refused["runtime_identity"]["message"]


@pytest.mark.parametrize("phase", ["prepared", "installed", "partial_switch", "switched", "completed"])
def test_status_uses_passive_recovery_evidence_and_preserves_original_target(tmp_path, monkeypatch, phase):
    seed(tmp_path)
    directory = tmp_path / ".auto-pm/reports" / f"{check.EVIDENCE_PREFIX}{NEW}"
    write_json(directory / "state.json", {"release": NEW, "commit": COMMIT})
    backup = directory / "original-backup"
    if phase != "installed":
        backup.mkdir()
    if phase == "completed":
        write_json(directory / "receipt.json", {"release": NEW})

    def recovery(root, report, *, verify_trees):
        assert not verify_trees
        report.resume_phase, report.resume_from, report.resume_backup = phase, OLD, str(backup)

    monkeypatch.setattr(check, "check_release_slot", recovery)
    info = check.status(tmp_path)
    record, = info["candidates"]
    assert record["phase"] == phase and record["rollback_target"] == OLD
    assert record["backup_exists"] is backup.is_dir()
    assert record["tree_verification"] == "not_run"
    assert (record["receipt_status"] == "verified") is (phase == "completed")


def test_cli_rollback_keeps_user_guard_and_uses_shared_lock(tmp_path, monkeypatch):
    backup = tmp_path / "original backup"
    backup.mkdir()
    calls = []

    def rollback(root, selected):
        assert root == tmp_path and selected == backup
        calls.append("locked rollback")
        return {"active": OLD, "identity": {"effective_release_id": OLD}}

    monkeypatch.setattr(release_wiring, "real_rollback", rollback, raising=False)
    monkeypatch.setattr(release, "refuse_agent_approval", lambda *a: calls.append("approval"))
    monkeypatch.setattr(release, "warn_runtime_identity", lambda *a: calls.append("identity"))
    result = CliRunner().invoke(release.release_group, ["rollback", str(backup), "--json"],
                                obj=SimpleNamespace(control_root=tmp_path, workspace_root=tmp_path))
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["active"] == OLD and "status" in data["next_step"]
    assert calls == ["approval", "identity", "locked rollback"]

@pytest.mark.parametrize("later_active", [OLD, "1.0.0-ccccccc"])
def test_completed_receipt_is_archived_after_rollback_or_later_deploy(tmp_path, later_active):
    base = seed(tmp_path)
    write_json(base / "active_release.json", {"release_id": later_active})
    write_json(base / "previous_release.json", {"release_id": NEW if later_active != OLD else "1.0.0-initial"})
    directory = tmp_path / ".auto-pm/reports" / f"{check.EVIDENCE_PREFIX}{NEW}"
    state = {"release": NEW, "commit": COMMIT, "old_release": OLD, "change_id": "CHG-SCPT-2099-901",
             "decision_id": "DEC-20990101-DAAAAAAA", "confirmation": "user-confirmation:synthetic-history",
             "approver": "Synthetic", "backup": str(directory / "original backup")}
    write_json(directory / "state.json", state)
    plan = DeployPlan(NEW, OLD, COMMIT, state["confirmation"], state["approver"], (), directory, directory,
                      decision_id=state["decision_id"])
    path = write_receipt(plan, change_id=state["change_id"], backup=state["backup"], entry_sha256="a"*64,
                         checks_sha256="b"*64, rollback_command=f"main.py release rollback {state['backup']}")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    info = check.status(tmp_path)
    assert not info["candidates"]
    history, = info["historical_receipts"]
    assert history["receipt_status"] == "identity_matched" and not history["verified"]
    assert not history["can_resume"] and not history["rollback_command"]
    assert info["last_receipt"] == history["receipt"] and info["next_step"] != history["next_step"]
    write_json(directory / "receipt.json", {**receipt, "commit": "d" * 40})
    altered = check.status(tmp_path)
    assert not altered["historical_receipts"] and not altered["candidates"][0]["can_resume"]

def test_rejected_rollback_keeps_diagnostic_and_next_step_in_json(tmp_path, monkeypatch):
    def reject(*args):
        raise release.ops.ReleaseOpsError("原备份摘要不符")

    monkeypatch.setattr(release_wiring, "real_rollback", reject)
    monkeypatch.setattr(release, "refuse_agent_approval", lambda *args: None)
    monkeypatch.setattr(release, "warn_runtime_identity", lambda *args: None)
    result = CliRunner().invoke(release.release_group, ["rollback", str(tmp_path), "--json"],
                                obj=SimpleNamespace(control_root=tmp_path, workspace_root=tmp_path))
    assert result.exit_code == 1
    data = json.loads(result.output)
    assert not data["ok"] and "摘要" in data["message"] and "release status" in data["next_step"]
