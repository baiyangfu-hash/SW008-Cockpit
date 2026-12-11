"""Portable & installed-wheel acceptance tests for Slice 1A:
single-project isolated read-only onboarding, account-local runtime locator,
stage+assignment role resolution, requirement clarity gating, and real QML GUI handoff.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.agent_onboard_service import (
    AgentOnboardError,
    AgentOnboardService,
)
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.local_project_registration import (
    active_local_ids,
    detach_local_child,
    local_child_git_identity,
    preview_child_git_recovery,
    read_local_project,
    reattach_local_child,
    recover_child_git,
    register_local_folder,
)
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.project_center import center_projects, detach_project
from auto_pm.application.core.project_git_conversion import (
    convert_git_binding,
    preview_git_conversion,
    preview_git_recovery,
    recover_git_binding,
)
from auto_pm.contracts.mission import AuthorityEnvelope
from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    detach_personal_root,
    has_git_boundary,
    personal_state_root,
    register_personal_workspace,
)
from auto_pm.infrastructure.runtime_locator import (
    SCHEMA_VERSION as LOCATOR_SCHEMA_VERSION,
)
from auto_pm.infrastructure.runtime_locator import (
    RuntimeLocatorError,
    locator_path,
    read_runtime_locator,
    record_runtime_locator,
)
from auto_pm.ui.cli.__main__ import cli


def test_recover_git_binding_keeps_original_draft_order_checkpoint_and_history(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "合成恢复工程"
    folder.mkdir()
    if has_git_boundary(folder):
        # The cloud sandbox mounts an empty marker above disposable test
        # folders. On the Windows runner these paths have no enclosing marker.
        assert all(marker.is_dir() and not any(marker.iterdir()) for parent in folder.parents
                   if (marker := parent / ".git").exists())
        monkeypatch.setattr("auto_pm.infrastructure.personal_workspace.has_git_boundary",
                            lambda path: (Path(path) / ".git").exists())
    slot = register_personal_workspace(folder)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    service = AgentOnboardService(folder)
    old = service.build_handoff(pid, cli_argv=[])["command"]
    store = ContinuityStore(folder)
    draft = PlanningDraft.from_intent(PmIntent(
        request_id="REQ-REBIND", subject_project_id=pid,
        objective="保留原个人草稿", acceptance_criteria=("原编号可读",),
    ))
    store.create_planning_draft(draft)
    # Import a synthetic historical Run into the fixture. Plain folders cannot
    # create real Runs through product gates, which remain in force.
    now = "2026-12-09T00:00:00Z"
    head = "a" * 40
    authority = AuthorityEnvelope.model_validate({
        "envelope_id": "AUTH-REBIND", "subject_project_id": pid,
        "change_id": "CHG-REBIND", "decision_id": "DEC-REBIND",
        "scope_paths": ["app.py"], "valid_from": now, "expires_at": "2099-01-01T00:00:00Z",
        "audit": {"created_by": "fixture", "approved_by": "fixture", "created_at": now,
                  "approved_at": now, "source_fingerprint": "sha256:" + "a" * 64},
    })
    with closing(sqlite3.connect(store.db_path)) as db, db:
        db.execute("""INSERT INTO work_items (
            work_id, subject_project_id, kind, title, state, owner, read_only, authorization_ref,
            scope_json, scope_hash, source_fingerprint, version, created_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            "WORK-REBIND", pid, "FEATURE", "原工单", "ACTIVE", "fixture", 0, "DEC-REBIND",
            '["app.py"]', "", "", 1, now, now,
        ))
        db.execute("INSERT INTO mission_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
            "MIS-REBIND", pid, "原工单", "恢复原工单", "ACTIVE", "WORK-REBIND",
            '["readback"]', authority.model_dump_json(), 1, "fixture", now, now,
        ))
        db.execute("""INSERT INTO run_items (
            run_id, work_id, state, executor_id, adapter, owned_paths_json, declared_dirty_paths_json,
            git_head, worktree_path, version, created_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (
            "RUN-REBIND", "WORK-REBIND", "RUNNING", "fixture", "codex", '["app.py"]', "[]",
            head, str(slot / ".auto-pm" / "worktrees" / "station"), 1, now, now,
        ))
        db.execute("INSERT INTO checkpoints VALUES (?,?,?,?,?,?,?,?)", (
            "CHECK-REBIND", "RUN-REBIND", 1, "原断点", head, "[]", "[]", now,
        ))

    runner = CliRunner()
    before = runner.invoke(cli, ["-w", str(folder), *old])
    assert before.exit_code == 0, before.output
    original = json.loads(before.output)["resume_pointers"]
    assert original["missions"][0]["checkpoint_id"] == "CHECK-REBIND"
    assert json.loads(before.output)["next_action"] == "REVIEW_HANDOFF_EVIDENCE"
    row, = original["missions"]
    assert row["resume_action"] == "REVIEW_HANDOFF_EVIDENCE" and row["workstation_path"] == ""
    assert "原审批" in row["workstation_status"] and "原工位" in row["workstation_status"]
    _git(folder, "init", "-b", "main")
    _git(folder, "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "--allow-empty", "-m", "existing local history")
    _git(folder, "remote", "add", "origin", "https://example.invalid/example/project")
    _git(folder, "config", "core.hooksPath", ".existing-hooks")
    hooks = folder / ".existing-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_bytes(b"existing hook\n")
    original_git = _snapshot_tree(folder)
    ledger_bytes = store.db_path.read_bytes()

    assert runner.invoke(cli, ["-w", str(folder), *old]).exit_code != 0
    with pytest.raises(PersonalWorkspaceError, match="工程中心"):
        register_personal_workspace(folder)
    plan = preview_git_recovery(folder)
    assert plan.slot == slot and plan.project_id == pid
    # Closing the preview leaves the old binding intact. Interrupt before the
    # atomic publication and confirm that retry does not require data repair.
    assert _snapshot_tree(folder) == original_git
    assert not (slot / "managed-git").exists()
    rename = Path.rename

    def interrupt_publish(path: Path, destination: Path) -> Path:
        if destination == slot / "managed-git":
            raise OSError("synthetic publication interruption")
        return rename(path, destination)

    with monkeypatch.context() as interruption:
        interruption.setattr(Path, "rename", interrupt_publish)
        with pytest.raises(PersonalWorkspaceError, match="安全重试"):
            recover_git_binding(plan)
    assert not (slot / "managed-git").exists()
    assert store.db_path.read_bytes() == ledger_bytes

    assert recover_git_binding(plan) == recover_git_binding(plan) == slot
    assert personal_state_root(folder) == slot
    assert set(slot.parent.iterdir()) == {slot}
    assert _snapshot_tree(folder) == original_git
    assert store.db_path.read_bytes() == ledger_bytes
    refused = runner.invoke(cli, ["-w", str(folder), *old])
    assert refused.exit_code != 0 and "重新复制 Agent" in refused.output
    new = service.build_handoff(pid, cli_argv=[])["command"]
    readback = runner.invoke(cli, ["-w", str(folder), *new])
    assert readback.exit_code == 0, readback.output
    assert json.loads(readback.output)["resume_pointers"] == original
    reopened = ContinuityStore(folder)
    assert reopened.get_planning_draft(draft.request_id) == draft
    assert reopened.get_checkpoint("CHECK-REBIND").summary == "原断点"
    reopened.close_read_snapshot()

    moved = tmp_path / "原目录留存"
    folder.rename(moved)
    folder.mkdir()
    _git(folder, "init")
    with pytest.raises(PersonalWorkspaceError, match="无法证明"):
        preview_git_recovery(folder)
    assert runner.invoke(cli, ["-w", str(folder), *new]).exit_code != 0
    assert store.db_path.read_bytes() == ledger_bytes


def test_converted_single_git_root_plans_and_opens_original_work_order(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "single-project"
    folder.mkdir()
    # Exclude only the empty guard mounts present in this Linux sandbox.
    placeholders = {parent / ".git" for parent in folder.parents
                    if (parent / ".git").is_dir() and not any((parent / ".git").iterdir())}
    if placeholders:
        normal_stat = Path.stat
        normal_lstat = os.lstat

        def stat_without_placeholders(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path in placeholders:
                raise FileNotFoundError(2, "synthetic guard mount excluded")
            return normal_stat(path, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", stat_without_placeholders)
        def lstat_without_placeholders(path, *args, **kwargs):
            if not isinstance(path, int) and Path(os.fsdecode(path)) in placeholders:
                raise FileNotFoundError(2, "synthetic guard mount excluded")
            return normal_lstat(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", lstat_without_placeholders)
    (folder / ".copier-answers.yml").write_text(
        "stack: python\nproject_id: SW-2099-034\nproject_name: Synthetic\nbusiness_line: SW\n", encoding="utf-8",
    )
    source = folder / "app.py"
    source.write_bytes(b"VALUE = 1\n")
    original_source = source.read_bytes()
    slot = register_personal_workspace(folder)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    original_draft = PlanningDraft.from_intent(PmIntent(
        request_id="REQ-ORIGINAL-ROOT", subject_project_id=pid,
        objective="原目录草稿", acceptance_criteria=("保留原草稿",),
    ))
    ContinuityStore(folder).create_planning_draft(original_draft)
    plan = preview_git_conversion(folder)
    assert plan.action == "initialize"
    assert convert_git_binding(plan) == slot
    assert source.read_bytes() == original_source
    assert ContinuityStore(folder).get_planning_draft(original_draft.request_id) == original_draft
    assert not ApprovalProofService(folder).registry_path.exists()
    assert AgentOnboardService(folder).onboard(project_id=pid)["project"]["managed_git"]

    # Only the synthetic user sets up the approval policy and Git baseline.
    pin = "ProjectCenterFixture01"
    ApprovalProofService(folder).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    _git(folder, "add", ".")
    _git(folder, "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "-m", "synthetic baseline")
    vault = _bind_synthetic_spec_vault(tmp_path)
    AgentRegistryService(folder).register("gemini")
    credential = tmp_path / "agent.key"
    DeskCredentialStore(folder).issue_to_file("gemini", pin=pin, destination=credential)

    runner = CliRunner()
    req = "REQ-ROOT-GIT-CONVERSION"

    def approve(req: str, scope: str):
        planned = runner.invoke(cli, [
            "-w", str(folder), "pm", "plan", "--project-id", pid, "--request-id", req,
            "--objective", "把 VALUE 改为 2 并通过合成校验", "--acceptance", "VALUE is 2",
            "--kind", "iteration", "--scope", scope, "--declared-dirty", scope,
            "--risk", "常量更新", "--non-goal", "不改其他文件", "--allowed-provider", "gemini",
            "--original-request", "把 VALUE 改为 2", "--safety-circuit", "否",
            "--check", "git -C {worktree} diff --check => 0", "--rollback", "恢复常量",
        ])
        assert planned.exit_code == 0, planned.output
        return PmFacadeService(folder).approve_pending_planning_scope_card(
            req, expected_plan_hash=json.loads(planned.output)["plan_hash"], approver="",
            approval_evidence_ref="", approval_pin=pin,
        )

    approval = approve(req, "app.py")
    MissionSwitchService(folder).switch(
        project_id=pid, to_mission_id=approval.mission_id, reason="合成测试", summary="领取原单",
        as_owner="", approval_evidence_ref="", approval_pin=pin,
    )
    for key in tuple(os.environ):
        if key.upper().startswith("CODEX_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(credential))
    claimed = runner.invoke(cli, [
        "-w", str(folder), "agent", "desk", "claim", "--project-id", pid, "--request-id", req,
    ])
    assert claimed.exit_code == 0, claimed.output
    receipt = json.loads(claimed.output)
    assert Path(receipt["workstation"]).is_relative_to(slot)
    checkpoint = runner.invoke(cli, [
        "-w", str(folder), "continuity", "checkpoint", "create", "--checkpoint-id", "CHECK-ROOT-GIT",
        "--run-id", receipt["run_id"], "--owner", "manual:gemini", "--lease-wallet", "--summary",
        "原工作断点", "--evidence", "synthetic readback", "--idempotency-key", "checkpoint-root-git",
    ])
    assert checkpoint.exit_code == 0, checkpoint.output
    service = AgentOnboardService(folder)
    order, = service.onboard(project_id=pid)["resume_pointers"]["missions"]
    assert order["mission_id"] == approval.mission_id and order["run_id"] == receipt["run_id"]
    assert order["request_id"] == req and order["checkpoint_id"] == "CHECK-ROOT-GIT"
    assert order["approved_specifications"] == [{"spec_id": "PY-101", "version": "1.0"}]
    assert order["specification_verification"] == "verified"
    assert source.read_bytes() == original_source
    # Separate entry-point processes must locate the same Run from the ledger.
    # A retained Markdown file references a fictitious competing work order.
    (folder / "README.md").write_text("Legacy transcript: REQ-FAKE and RUN-FAKE", encoding="utf-8")
    env, installed = _child_env(isolated_profile)
    cli_argv = [sys.executable, "-I", "-X", "utf8", "-m", "auto_pm"] if installed else [
        sys.executable, "-X", "utf8", "-m", "auto_pm",
    ]
    handoff = service.build_handoff(pid, cli_argv=[*cli_argv, "-w", str(folder)])
    before = _snapshot_tree(slot)
    for session in ("first", "second"):
        observed = subprocess.run(
            handoff["command"], env={**env, "AUTO_PM_AGENT": "gemini", "GEMINI_CLI_SESSION_ID": session},
            capture_output=True, encoding="utf-8", timeout=45,
        )
        assert observed.returncode == 0, observed.stdout or observed.stderr
        report = json.loads(observed.stdout)
        assert report["resume_pointers"]["missions"] == [order]
        assert report["handoff_source"] == "ledger" and report["legacy_handoff_usage"] == "reference_only"
        assert "REQ-FAKE" not in observed.stdout
    assert _snapshot_tree(slot) == before
    _check_refused_handoffs(folder, slot, pid, req, receipt, approval.decision_id)
    moved_vault = vault.with_name("temporarily unplugged")
    vault.rename(moved_vault)
    try:
        report = service.onboard(project_id=pid)
        unavailable, = report["resume_pointers"]["missions"]
        assert unavailable["checkpoint_id"] == order["checkpoint_id"]
        assert unavailable["approved_specifications"] == order["approved_specifications"]
        assert unavailable["specification_verification"] == "unverified"
        assert report["next_action"] == "REVIEW_ORDER_SPECIFICATIONS"
    finally:
        moved_vault.rename(vault)

    # Park two independently approved orders through the owner and desk entry points.
    from auto_pm.ui.personal_cockpit import _handoff_text

    switch = MissionSwitchService(folder)
    with monkeypatch.context() as owner:
        owner.delenv("AUTO_PM_AGENT")
        switch.park(mission_id=approval.mission_id, reason="合成暂停", summary="第一个断点", approval_pin=pin)
        second = approve("REQ-SECOND-STATION", "extra.py")
        switch.switch(project_id=pid, to_mission_id=second.mission_id, reason="合成测试", summary="第二张单",
                      as_owner="", approval_evidence_ref="", approval_pin=pin)
    second_claim = runner.invoke(cli, [
        "-w", str(folder), "agent", "desk", "claim", "--project-id", pid, "--request-id", "REQ-SECOND-STATION",
    ])
    assert second_claim.exit_code == 0, second_claim.output
    with monkeypatch.context() as owner:
        owner.delenv("AUTO_PM_AGENT")
        switch.park(mission_id=second.mission_id, reason="合成暂停", summary="第二个断点", approval_pin=pin)
    unchanged = _snapshot_tree(slot)
    result = runner.invoke(cli, ["-w", str(folder), "agent", "onboard", "--project-id", pid, "--json"])
    assert result.exit_code == 0, result.output
    parked = json.loads(result.output)
    assert parked["next_action"] == "CONFIRM_ORIGINAL_MISSION" and parked["zero_orders"] is False
    rows = parked["resume_pointers"]["missions"]
    assert {row["request_id"] for row in rows} == {req, "REQ-SECOND-STATION"}
    assert all(row["resume_action"] == parked["next_action"] and row["checkpoint_id"] for row in rows)
    assert "请本人确认" in _handoff_text(parked)
    assert all(row["request_id"] in _handoff_text(parked) for row in rows)
    assert _snapshot_tree(slot) == unchanged

    decisions = slot / ".auto-pm" / "decisions"
    first_file = decisions / (approval.decision_id + ".json")
    second_file = decisions / (second.decision_id + ".json")
    original_bytes = first_file.read_bytes()
    first_file.write_bytes(second_file.read_bytes())
    try:
        swapped = runner.invoke(cli, ["-w", str(folder), "agent", "desk", "orient", "--project-id", pid, "--request-id", req])
        assert swapped.exit_code == 1 and "原审批" in json.loads(swapped.output)["reason"]
        rows = service.onboard(project_id=pid)["resume_pointers"]["missions"]
        assert {row["request_id"]: row["resume_action"] for row in rows} == {
            req: "REVIEW_HANDOFF_EVIDENCE", "REQ-SECOND-STATION": "CONFIRM_ORIGINAL_MISSION",
        }
    finally:
        first_file.write_bytes(original_bytes)
    assert _snapshot_tree(slot) == unchanged


def _check_refused_handoffs(folder: Path, slot: Path, pid: str, req: str, receipt: dict, decision_id: str) -> None:
    from auto_pm.ui.personal_cockpit import _handoff_text

    runner = CliRunner()
    station = Path(receipt["workstation"])
    decision = slot / ".auto-pm" / "decisions" / (decision_id + ".json")
    saved_decision = decision.read_bytes()
    db = ContinuityStore(folder).db_path
    # Reproduce the READY interval before a claim would write its first RUNNING receipt.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE run_items SET state='READY' WHERE run_id=?", (receipt["run_id"],))

    def refused(*reasons: str) -> None:
        ledger = {f.name: f.read_bytes() for f in db.parent.glob(db.name + "*")}
        cmd = ["-w", str(folder), "agent"]
        result = runner.invoke(cli, [*cmd, "onboard", "--project-id", pid, "--json"])
        assert result.exit_code == 0, result.output
        report = json.loads(result.output)
        assert report["zero_orders"] is False and report["next_action"] == "REVIEW_HANDOFF_EVIDENCE"
        row, = report["resume_pointers"]["missions"]
        assert row["request_id"] == req and row["run_id"] == receipt["run_id"]
        assert row["checkpoint_id"] == "CHECK-ROOT-GIT" and row["workstation_path"] == ""
        assert row["resume_action"] == report["next_action"]
        board = PmCockpitService(folder).snapshot().boards[0].active[0]
        assert board.workstation_path == "" and board.workstation_status == row["workstation_status"]
        for reason in reasons:
            assert reason in row["workstation_status"] and reason in _handoff_text(report)
        for action in ("orient", "claim"):
            result = runner.invoke(cli, [*cmd, "desk", action, "--project-id", pid, "--request-id", req])
            assert result.exit_code == 1 and all(r in json.loads(result.output)["reason"] for r in reasons), result.output
        # Includes all events, draft, Run, lease, and checkpoint rows.
        assert {f.name: f.read_bytes() for f in db.parent.glob(db.name + "*")} == ledger

    decision.unlink()
    refused("原审批")
    # The file is well-formed and still names this Decision, but its approved order is different.
    foreign = json.loads(saved_decision)
    foreign["metadata"]["planning_approval"]["request_id"] = "REQ-ANOTHER-ORDER"
    decision.write_text(json.dumps(foreign), encoding="utf-8")
    refused("原审批")
    decision.write_bytes(saved_decision)
    saved = station.with_name("saved-original")
    station.rename(saved)
    refused("原工位")
    decision.unlink()
    refused("原审批", "原工位")
    decision.write_bytes(saved_decision)
    # Even a replacement at the same pathname carrying the original Git pointer must be refused.
    station.mkdir()
    shutil.copyfile(saved / ".git", station / ".git")
    refused("原工位")
    (station / ".git").unlink()
    station.rmdir()
    saved.rename(station)
    result = runner.invoke(cli, ["-w", str(folder), "agent", "desk", "claim", "--project-id", pid, "--request-id", req])
    assert result.exit_code == 0 and json.loads(result.output)["run_id"] == receipt["run_id"], result.output


def test_recover_or_detach_an_invalid_child_binding_in_the_original_roster(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    folders = [parent / name for name in ("original", "stale")]
    for folder in folders:
        folder.mkdir()
    if has_git_boundary(parent):
        assert all(marker.is_dir() and not any(marker.iterdir()) for part in parent.parents
                   if (marker := part / ".git").exists())
        monkeypatch.setattr(
            "auto_pm.application.core.local_project_registration.has_git_boundary",
            lambda folder: any((part / ".git").exists() for part in (folder, *folder.parents) if part != Path("/tmp")),
        )
    slot = register_personal_workspace(parent)
    original, stale = [register_local_folder(parent, folder) for folder in folders]
    service = AgentOnboardService(parent)
    old = service.build_handoff(original.project_id, cli_argv=[])["binding_identity"]
    _git(folders[0], "init")
    assert next(item for item in center_projects() if item.project_id == original.project_id).status == "子登记不可用"
    with pytest.raises(AgentOnboardError):
        service.onboard(project_id=original.project_id, expect_identity=old)
    recover_child_git(preview_child_git_recovery(parent, original.project_id))
    result = service.onboard(project_id=original.project_id)
    assert result["project"]["project_id"] == original.project_id
    assert result["project"]["has_git"] and result["project"]["binding_identity"] != old
    assert personal_state_root(parent) == slot

    folders[1].rename(parent / "preserved")
    folders[1].mkdir()
    _git(folders[1], "init")
    with pytest.raises(PersonalWorkspaceError, match="无法证明"):
        preview_child_git_recovery(parent, stale.project_id)
    entry = next(item for item in center_projects() if item.project_id == stale.project_id)
    existing = _snapshot_tree(parent)
    detach_project(entry)
    assert _snapshot_tree(parent) == existing
    assert next(item for item in center_projects() if item.project_id == stale.project_id).status == "已解除接管"
    assert (slot / "local-projects" / stale.project_id / "registration.json").is_file()
    with pytest.raises(AgentOnboardError, match="已解除接管"):
        service.onboard(project_id=stale.project_id)


@pytest.mark.parametrize("order", ["detach-first", "init-first"])
def test_detached_original_registration_recovers_git_in_two_confirmations(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch, order: str,
) -> None:
    folder = tmp_path / "合成解除恢复工程"
    folder.mkdir()
    (folder / "note.txt").write_bytes(b"synthetic note")
    if has_git_boundary(folder):
        assert all(marker.is_dir() and not any(marker.iterdir()) for parent in folder.parents
                   if (marker := parent / ".git").exists())
        monkeypatch.setattr("auto_pm.infrastructure.personal_workspace.has_git_boundary",
                            lambda path: (Path(path) / ".git").exists())
    slot = register_personal_workspace(folder)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    store = ContinuityStore(folder)
    draft = PlanningDraft.from_intent(PmIntent(
        request_id="REQ-DETACHED", subject_project_id=pid,
        objective="保留原个人草稿", acceptance_criteria=("原编号可读",),
    ))
    store.create_planning_draft(draft)
    ledger = store.db_path.read_bytes()
    if order == "detach-first":
        detach_personal_root(folder, slot)
        _git(folder, "init", "-b", "main")
    else:
        _git(folder, "init", "-b", "main")
        detach_personal_root(folder, slot)
    original_git = _snapshot_tree(folder)
    runner = CliRunner()
    with pytest.raises(PersonalWorkspaceError, match="工程中心"):
        personal_state_root(folder)
    with pytest.raises(PersonalWorkspaceError):
        register_personal_workspace(folder)
    assert runner.invoke(cli, ["-w", str(folder), "agent", "onboard", "--json"]).exit_code != 0

    plan = preview_git_recovery(folder)
    assert plan.slot == slot and plan.project_id == pid
    assert _snapshot_tree(folder) == original_git
    assert not (slot / "managed-git").exists()
    assert recover_git_binding(plan) == slot
    assert (slot / "managed-git").exists()
    row, = center_projects()
    assert row.recovery_state == "绑定已恢复，仍未接管"
    (folder / ".git").rename(tmp_path / "original-git")
    _git(folder, "init")
    assert row.recovery_state == "原绑定不可用"
    (folder / ".git").rename(tmp_path / "replacement-git")
    (tmp_path / "original-git").rename(folder / ".git")
    duplicate = slot.parent / ("a" * 24)
    duplicate.mkdir()
    try:
        assert row.recovery_state == "原绑定不可用"
        with pytest.raises(PersonalWorkspaceError, match="多份登记"):
            recover_git_binding(plan)
    finally:
        duplicate.rmdir()
    assert (slot / "detached").exists()
    with pytest.raises(PersonalWorkspaceError, match="已解除接管"):
        personal_state_root(folder)
    assert runner.invoke(cli, ["-w", str(folder), "agent", "onboard", "--json"]).exit_code != 0
    assert _snapshot_tree(folder) == original_git
    assert store.db_path.read_bytes() == ledger
    # Closing and reopening keeps the same registration; recovery is idempotent.
    assert preview_git_recovery(folder).slot == slot
    assert recover_git_binding(plan) == slot
    # Cancelling the second confirmation neither rolls back the binding nor activates.
    with pytest.raises(PersonalWorkspaceError):
        register_personal_workspace(folder)
    assert (slot / "detached").exists() and (slot / "managed-git").exists()
    assert register_personal_workspace(folder, reattach=True) == slot
    assert personal_state_root(folder) == slot
    assert not (slot / "detached").exists()
    reopened = ContinuityStore(folder)
    assert reopened.get_planning_draft(draft.request_id) == draft
    reopened.close_read_snapshot()
    assert _snapshot_tree(folder) == original_git
    assert store.db_path.read_bytes() == ledger


def test_detached_child_registration_recovers_from_parent_workspace(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    child = parent / "child"
    child.mkdir()
    (child / "note.txt").write_bytes(b"synthetic child")
    if has_git_boundary(parent):
        assert all(marker.is_dir() and not any(marker.iterdir()) for part in parent.parents
                   if (marker := part / ".git").exists())
        monkeypatch.setattr(
            "auto_pm.application.core.local_project_registration.has_git_boundary",
            lambda folder: any((part / ".git").exists() for part in (folder, *folder.parents)
                               if part != Path(folder.anchor)),
        )
    slot = register_personal_workspace(parent)
    pid = register_local_folder(parent, child).project_id
    detach_local_child(slot, pid, Path("child"))
    _git(child, "init", "-b", "main")
    original = _snapshot_tree(parent)
    with pytest.raises(PersonalWorkspaceError, match="已解除接管"):
        read_local_project(parent, slot, pid)
    assert pid not in active_local_ids(slot)

    recovery = preview_child_git_recovery(parent, pid)
    assert recovery.project_id == pid and recovery.folder == child
    recover_child_git(recovery)
    assert local_child_git_identity(slot, pid) == recovery.git_identity
    row = next(item for item in center_projects() if item.project_id == pid)
    assert row.recovery_state == "绑定已恢复，仍未接管"
    (child / ".git").rename(tmp_path / "original-child-git")
    assert row.recovery_state == "原绑定不可用"
    _git(child, "init")
    assert row.recovery_state == "原绑定不可用"
    (child / ".git").rename(tmp_path / "replacement-child-git")
    (tmp_path / "original-child-git").rename(child / ".git")
    assert (slot / "local-projects" / pid / "detached").exists()
    with pytest.raises(PersonalWorkspaceError, match="已解除接管"):
        read_local_project(parent, slot, pid)
    assert pid not in active_local_ids(slot)
    assert _snapshot_tree(parent) == original
    # Cancelling the second confirmation keeps the child detached.
    assert personal_state_root(parent) == slot
    reattach_local_child(parent, slot, pid)
    assert read_local_project(parent, slot, pid).project_id == pid
    assert pid in active_local_ids(slot)
    assert personal_state_root(parent) == slot
    assert _snapshot_tree(parent) == original


def test_detached_recovery_refuses_replaced_directory_and_changed_identity(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "合成拒绝工程"
    folder.mkdir()
    if has_git_boundary(folder):
        assert all(marker.is_dir() and not any(marker.iterdir()) for parent in folder.parents
                   if (marker := parent / ".git").exists())
        monkeypatch.setattr("auto_pm.infrastructure.personal_workspace.has_git_boundary",
                            lambda path: (Path(path) / ".git").exists())
    slot = register_personal_workspace(folder)
    detach_personal_root(folder, slot)
    _git(folder, "init", "-b", "main")
    plan = preview_git_recovery(folder)
    # A replaced directory at the same path cannot inherit the original registration.
    moved = tmp_path / "原目录留存"
    folder.rename(moved)
    folder.mkdir()
    _git(folder, "init")
    with pytest.raises(PersonalWorkspaceError, match="无法证明"):
        preview_git_recovery(folder)
    # The original registration must stay detached and unbound.
    assert not (slot / "managed-git").exists() and (slot / "detached").exists()
    shutil.rmtree(folder)
    moved.rename(folder)
    # A replaced .git after preview invalidates the confirmed plan.
    shutil.rmtree(folder / ".git")
    _git(folder, "init", "-b", "main")
    with pytest.raises(PersonalWorkspaceError, match="重新核对"):
        recover_git_binding(plan)
    assert not (slot / "managed-git").exists()
    assert (slot / "detached").exists()


@pytest.fixture
def isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return profile


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Capture every relative file/dir path and file SHA-256 digest under root."""
    if not root.exists():
        return {}
    snap: dict[str, str] = {}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_dir():
            snap[rel] = "<DIR>"
        elif item.is_file():
            snap[rel] = hashlib.sha256(item.read_bytes()).hexdigest()
    return snap


def _git(repo: Path, *args: str) -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"}
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _bind_synthetic_spec_vault(root: Path) -> Path:
    vault = root / "external-spec-vault"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "PY-101.md").write_bytes(b"---\nspec_id: PY-101\nversion: '1.0'\n---\n# Synthetic Python Spec\n")
    (vault / "spec_registry.json").write_bytes(
        json.dumps(
            {
                "schema_version": "spec-registry.v1",
                "specs": {
                    "PY-101": {
                        "domain": "python",
                        "lifecycle": "active",
                        "canonical_path": "PY-101.md",
                        "version": "1.0",
                    }
                },
            },
            ensure_ascii=False,
        ).encode()
    )
    bind_spec_vault(vault)
    return vault


def test_copied_onboard_refuses_invisible_registration_without_team_fallback(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "synthetic Git project"
    project.mkdir()
    _git(project, "init", "-b", "main")
    (project / "README.md").write_text("Synthetic checkout", encoding="utf-8")
    _git(project, "add", "README.md")
    _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Seed")
    slot = register_personal_workspace(project)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    prefix = ["--workspace", str(project), "--control-root", str(project)]
    handoff = AgentOnboardService(project).build_handoff(pid, cli_argv=prefix)
    copied = json.loads(handoff["clipboard_text"].splitlines()[-1])
    assert copied == handoff["command"]
    assert "--personal-handoff" in copied
    self_describing = [arg for arg in copied if arg != "--personal-handoff"]
    legacy = self_describing.copy()
    legacy_identity = legacy.index("--expect-identity") + 1
    legacy[legacy_identity] = handoff["binding_identity"].removeprefix("personal:")
    runner = CliRunner()

    def run(argv: list[str], exit_code: int = 0) -> dict[str, Any]:
        result = runner.invoke(cli, argv)
        assert result.exit_code == exit_code, result.output
        return dict(json.loads(result.output))

    before = _snapshot_tree(slot)
    assert run(copied)["zero_orders"] is True
    assert run(self_describing)["project"]["binding_identity"] == handoff["binding_identity"]
    assert run(legacy, 1)["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"

    redirected = tmp_path / "redirected"
    redirected.mkdir()
    data_home = "LOCALAPPDATA" if sys.platform == "win32" else "XDG_DATA_HOME"
    with monkeypatch.context() as other:
        other.setenv(data_home, str(redirected))
        if sys.platform == "darwin":
            other.setenv("HOME", str(redirected))
        refusal = run(copied, 1)
        assert refusal["reason_code"] == "PERSONAL_REGISTRATION_UNAVAILABLE"
        assert refusal["ok"] is False and "project" not in refusal
        assert "授权" in refusal["reason"] and str(slot) not in refusal["reason"]
        neutral = run(legacy, 1)
        assert neutral["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"
        assert "授权" not in neutral["reason"]
        assert run([*prefix, "agent", "onboard", "--json"], 1)["reason_code"] == "PERSONAL_PROJECT_NOT_REGISTERED"
        assert _snapshot_tree(redirected) == {}

        other_slot = register_personal_workspace(project)
        assert other_slot != slot and other_slot.name == slot.name
        other_before = _snapshot_tree(other_slot)
        # The wrong profile has independently registered the same checkout.
        assert run(copied, 1)["reason_code"] == "BINDING_IDENTITY_MISMATCH"
        assert _snapshot_tree(other_slot) == other_before

    wrong = copied.copy()
    wrong[wrong.index("--expect-identity") + 1] = "0" * 24
    assert run(wrong, 1)["reason_code"] == "BINDING_IDENTITY_MISMATCH"
    assert run(copied)["project"]["binding_identity"] == handoff["binding_identity"]
    assert _snapshot_tree(slot) == before


@pytest.mark.parametrize("probe", ["is_symlink", "lstat"])
def test_copied_personal_handoff_preserves_registration_access_denial(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch, probe: str,
) -> None:
    project = tmp_path / "synthetic personal"
    project.mkdir()
    slot = register_personal_workspace(project)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    handoff = AgentOnboardService(project).build_handoff(pid, cli_argv=["-w", str(project)])
    before = _snapshot_tree(isolated_profile)
    runner = CliRunner()
    original = getattr(Path, probe)

    def deny_bucket(path: Path) -> Any:
        if path == slot.parent:
            raise PermissionError(13, "synthetic denied registration probe", str(path))
        return original(path)

    with monkeypatch.context() as denial:
        denial.setattr(Path, probe, deny_bucket)
        for key in ("command", "clarify_command_template"):
            argv = handoff[key]
            result = runner.invoke(cli, argv)
            assert result.exit_code == 1, result.output
            refusal = json.loads(result.output)
            assert refusal["reason_code"] == "PERSONAL_REGISTRATION_UNAVAILABLE"
            assert str(slot.parent) not in refusal["reason"]
            assert "project" not in refusal

            old_argv = [arg for arg in argv if arg != "--personal-handoff"]
            old_argv[old_argv.index("--expect-identity") + 1] = handoff["binding_identity"].removeprefix("personal:")
            legacy = runner.invoke(cli, old_argv)
            assert legacy.exit_code == 1, legacy.output
            reason = json.loads(legacy.output)
            assert reason["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"
            assert "授权" not in reason["reason"] and str(slot.parent) not in reason["reason"]

    assert _snapshot_tree(isolated_profile) == before

    def broken_bucket(path: Path) -> Any:
        if path == slot.parent:
            raise OSError(5, "synthetic registration I/O failure", str(path))
        return original(path)

    with monkeypatch.context() as broken:
        broken.setattr(Path, probe, broken_bucket)
        result = runner.invoke(cli, handoff["command"])
        assert result.exit_code == 1
        assert "reason_code" not in json.loads(result.output)
        assert str(slot.parent) not in result.output

    identity = slot / "identity.json"
    identity.write_text("invalid registration JSON", encoding="utf-8")
    damaged = runner.invoke(cli, handoff["command"])
    assert damaged.exit_code == 1
    assert "reason_code" not in json.loads(damaged.output)
    assert str(slot.parent) not in damaged.output
    identity.write_text('{"schema":1,"checkout":"wrong checkout","identity":"wrong"}', encoding="utf-8")
    mismatch = runner.invoke(cli, handoff["command"])
    assert mismatch.exit_code == 1
    assert "不匹配" in json.loads(mismatch.output)["reason"]
    assert "reason_code" not in json.loads(mismatch.output)
    assert str(slot.parent) not in mismatch.output


def test_copied_child_handoff_distinguishes_registration_read_failures(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from auto_pm.application.core.local_project_registration import local_registration_evidence

    root = tmp_path / "synthetic studio"
    child = root / "selected-child"
    child.mkdir(parents=True)
    (child / "README.md").write_text("SYNTHETIC_CHILD_BODY", encoding="utf-8")
    slot = register_personal_workspace(root)
    pid = register_local_folder(root, child).project_id
    record = local_registration_evidence(slot, pid)
    original = record.read_bytes()
    service = AgentOnboardService(root)
    prefix = ["-w", str(root)]
    handoff = service.build_handoff(pid, cli_argv=prefix)
    before_profile = _snapshot_tree(isolated_profile)
    before_project = _snapshot_tree(root)
    commands = (handoff["command"], handoff["clarify_command_template"])
    runner = CliRunner()

    def refusal(argv: list[str]) -> dict[str, Any]:
        result = runner.invoke(cli, argv)
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is False and "project" not in payload
        assert str(slot) not in payload["reason"] and str(root) not in payload["reason"]
        assert "SYNTHETIC_CHILD_BODY" not in result.output
        return dict(payload)

    for argv in commands:
        ok = runner.invoke(cli, argv)
        assert ok.exit_code == 0, ok.output
        assert json.loads(ok.output)["project"]["binding_identity"] == handoff["binding_identity"]
        wrong = argv.copy()
        wrong[wrong.index("--expect-identity") + 1] = "0" * 24
        assert refusal(wrong)["reason_code"] == "BINDING_IDENTITY_MISMATCH"

    read_text = Path.read_text
    is_symlink = Path.is_symlink

    def deny_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == record:
            raise PermissionError(13, "synthetic child ACL", str(path))
        return read_text(path, *args, **kwargs)

    def deny_guard(path: Path) -> bool:
        if path == record:
            raise PermissionError(13, "synthetic child reparse denial", str(path))
        return is_symlink(path)

    for name, denied in (("read_text", deny_read), ("is_symlink", deny_guard)):
        with monkeypatch.context() as denied_profile:
            denied_profile.setattr(Path, name, denied)
            assert personal_state_root(root) == slot
            with pytest.raises(AgentOnboardError) as copied:
                service.build_handoff(pid, cli_argv=prefix)
            assert copied.value.reason_code == "PERSONAL_REGISTRATION_UNAVAILABLE"
            assert str(record) not in str(copied.value)
            for argv in commands:
                assert refusal(argv)["reason_code"] == "PERSONAL_REGISTRATION_UNAVAILABLE"

    def fail_read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == record:
            raise OSError(5, "synthetic read failure", str(path))
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as failing_profile:
        failing_profile.setattr(Path, "read_text", fail_read)
        for argv in commands:
            payload = refusal(argv)
            assert "reason_code" not in payload and "登记读取失败" in payload["reason"]

    record.unlink()
    for argv in commands:
        payload = refusal(argv)
        assert "reason_code" not in payload and "未登记" in payload["reason"]

    record.write_text("{ invalid json", encoding="utf-8")
    for argv in commands:
        payload = refusal(argv)
        assert "reason_code" not in payload and "格式无效" in payload["reason"]

    wrong_record = json.loads(original)
    wrong_record["project_id"] = "SW-2099-882"
    record.write_text(json.dumps(wrong_record), encoding="utf-8")
    for argv in commands:
        payload = refusal(argv)
        assert "reason_code" not in payload and "不符" in payload["reason"]

    record.write_bytes(original)
    assert _snapshot_tree(isolated_profile) == before_profile
    assert _snapshot_tree(root) == before_project


def test_team_handoff_distinguishes_missing_roster_for_local_shaped_id(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "team fixture"
    project = root / "fixture"
    project.mkdir(parents=True)
    pid = "LOCAL-0123456789ABCDEF"
    (project / ".copier-answers.yml").write_text(json.dumps({
        "project_id": pid, "project_name": "Team fixture", "stack": "python",
    }), encoding="utf-8")
    registry = root / REGISTRY
    registry.parent.mkdir()
    registry.write_text(json.dumps({
        "schema_version": "workspace-registry.v1",
        "projects": [{"project_id": pid, "project_root": "fixture", "development_root": "fixture"}],
    }), encoding="utf-8")
    built = AgentOnboardService(root).build_handoff(pid, cli_argv=["-w", str(root)])
    commands = [json.loads(line) for line in built["clipboard_text"].splitlines() if line.startswith("[")]
    assert commands == [built["clarify_command_template"], built["command"]]
    runner = CliRunner()
    for argv in commands:
        assert "--team-handoff" in argv and "--personal-handoff" not in argv
        original = runner.invoke(cli, argv)
        assert original.exit_code == 0, original.output
        assert json.loads(original.output)["project"]["binding_identity"] == built["binding_identity"]
        invalid = argv.copy()
        invalid[invalid.index("--expect-identity") + 1] = "team-workspace:" + "0" * 24
        mismatch = runner.invoke(cli, invalid)
        assert mismatch.exit_code == 1
        assert json.loads(mismatch.output)["reason_code"] == "BINDING_IDENTITY_MISMATCH"

    registry.unlink()
    before = _snapshot_tree(isolated_profile)
    for argv in commands:
        with monkeypatch.context() as deny_fallback:
            def no_personal_probe(*_args: Any, **_kwargs: Any) -> None:
                raise AssertionError("A team handoff cannot look up a personal registration")

            deny_fallback.setattr(
                "auto_pm.application.core.agent_onboard_service.personal_state_root", no_personal_probe,
            )
            deny_fallback.setattr(
                "auto_pm.application.core.workspace_context_service.WorkspaceContextService._personal_mapping",
                no_personal_probe,
            )
            result = runner.invoke(cli, argv)
        assert result.exit_code == 1, result.output
        assert "Workspace Registry 不存在" in json.loads(result.output)["reason"]
        assert "请在原工作空间核对团队名册" in result.output
        assert "授权" not in result.output and "studio open" not in result.output
        old_argv = [arg for arg in argv if arg != "--team-handoff"]
        old_argv[old_argv.index("--expect-identity") + 1] = built["binding_identity"].split(":", 1)[1]
        legacy = runner.invoke(cli, old_argv)
        assert legacy.exit_code == 1, legacy.output
        assert json.loads(legacy.output)["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"
        assert "授权" not in legacy.output
    assert _snapshot_tree(isolated_profile) == before


def _team_fixture_project(root: Path, pid: str) -> None:
    project = root / "fixture"
    project.mkdir(parents=True)
    (project / ".copier-answers.yml").write_text(json.dumps({
        "project_id": pid, "project_name": "Synthetic team", "stack": "python",
    }), encoding="utf-8")
    (project / "README.md").write_text("Synthetic document", encoding="utf-8")
    registry = root / REGISTRY
    registry.parent.mkdir()
    registry.write_text(json.dumps({
        "schema_version": "workspace-registry.v1",
        "projects": [{"project_id": pid, "project_root": "fixture", "development_root": "fixture"}],
    }), encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")


def _create_team_fixture_order(store: IntakeStore, pid: str, mission_id: str, now: datetime) -> None:
    from auto_pm.application.core.mission_service import MissionService

    authority = AuthorityEnvelope.model_validate({
        "envelope_id": "Synthetic authority", "subject_project_id": pid, "change_id": "CHG-FIXTURE",
        "decision_id": "DEC-FIXTURE", "scope_paths": ["fixture/README.md"],
        "valid_from": now - timedelta(hours=1), "expires_at": now + timedelta(hours=1),
        "audit": {"created_by": "Fixture", "created_at": now, "approved_by": "Fixture", "approved_at": now,
                  "source_fingerprint": "sha256:" + "a" * 64},
    })
    MissionService(store.workspace_root, store=store).create(
        mission_id=mission_id, subject_project_id=pid, title="Synthetic original order",
        objective="Verify the selected ledger", acceptance_criteria=["Copy and replay the same binding"],
        authority=authority, created_by="Fixture", idempotency_key=mission_id,
    )


@pytest.mark.parametrize("ledger_source", ["workspace", "personal"])
def test_team_clipboard_uses_only_original_ledger(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch, ledger_source: str,
) -> None:
    from auto_pm.infrastructure.continuity_store import ContinuityStoreBindingError

    root = tmp_path / "team"
    pid = "SW-2099-881"
    mission_id = f"TEAM-{ledger_source.upper()}-ORDER"
    _team_fixture_project(root, pid)
    slot = register_personal_workspace(root) if ledger_source == "personal" else None
    store = IntakeStore(root)
    now = datetime.now(UTC)
    store.initialize(now.isoformat(), "synthetic")
    _create_team_fixture_order(store, pid, mission_id, now)
    cockpit = PmCockpitService(root, store=store)
    prefix = ["-w", str(root)]
    runner = CliRunner()

    def deny_profile(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(13, "synthetic profile is not visible", str(isolated_profile))

    def capture() -> tuple[dict[str, Any], list[str], list[str]]:
        copied = cockpit.build_agent_handoff(pid, cli_argv=prefix)
        clarify, onboard = [json.loads(line) for line in copied["clipboard_text"].splitlines()
                            if line.startswith("[")]
        clarify[clarify.index("--objective") + 1] = "Verify the original synthetic order and read-only scope"
        clarify.extend(["--acceptance", "Existing order ID is preserved", "--scope", "fixture/README.md"])
        assert copied["binding_identity"].startswith(f"team-{ledger_source}:")
        return copied, onboard, clarify

    with monkeypatch.context() as profile:
        if ledger_source == "workspace":
            profile.setattr("auto_pm.infrastructure.continuity_store.personal_state_root", deny_profile)
            profile.setattr("auto_pm.application.core.agent_onboard_service.personal_state_root", deny_profile)
            profile.setattr("auto_pm.application.core.planning_change_service.personal_state_root", deny_profile)
            profile.setattr("auto_pm.domain.change.decision_service.personal_state_root", deny_profile)
        handoff, onboard, clarify = capture()
        if slot is not None:
            from_center = AgentOnboardService(root).build_handoff(
                pid, cli_argv=prefix, selected_team=True, selected_slot=slot,
            )
            assert from_center["binding_identity"] == handoff["binding_identity"]
        for argv in (onboard, clarify):
            result = runner.invoke(cli, argv)
            assert result.exit_code == 0, result.output
            payload = json.loads(result.output)
            assert payload["project"]["binding_identity"] == handoff["binding_identity"]
            if argv is onboard:
                assert payload["zero_orders"] is False and mission_id in result.output
            else:
                assert payload["read_only"] is True and payload["validated_scope_paths"] == ["fixture/README.md"]
                assert mission_id not in result.output

            legacy = argv.copy()
            legacy[legacy.index("--expect-identity") + 1] = "0" * 24
            old = runner.invoke(cli, legacy)
            assert old.exit_code == 1 and json.loads(old.output)["reason_code"] == "HANDOFF_SOURCE_UNAVAILABLE"

    if slot is not None:
        # Reading the originally personal ledger must stop before checking any workspace fallback.
        with monkeypatch.context() as profile:
            profile.setattr("auto_pm.infrastructure.continuity_store.personal_state_root", deny_profile)

            def no_alternate(*_args: Any, **_kwargs: Any) -> None:
                raise AssertionError("alternate ledger must not be selected")

            profile.setattr(ContinuityStore, "_current_binding", no_alternate)
            for argv in (onboard, clarify):
                refused = runner.invoke(cli, argv)
                assert refused.exit_code == 1, refused.output
                payload = json.loads(refused.output)
                assert payload["reason_code"] == "TEAM_LEDGER_UNAVAILABLE"
                assert "project" not in payload and "zero_orders" not in payload
                assert str(slot) not in payload["reason"] and mission_id not in refused.output
        redirected = tmp_path / "redirected-profile"
        redirected.mkdir()
        with monkeypatch.context() as profile:
            profile.setenv("LOCALAPPDATA", str(redirected))
            profile.setenv("XDG_DATA_HOME", str(redirected))
            profile.setenv("HOME", str(redirected))
            for argv in (onboard, clarify):
                refused = runner.invoke(cli, argv)
                assert refused.exit_code == 1, refused.output
                payload = json.loads(refused.output)
                assert payload["reason_code"] == "TEAM_LEDGER_UNAVAILABLE"
                assert "project" not in payload and "zero_orders" not in payload
    else:
        # A DB at the same path after a replace is no longer the copied DB.
        replacement = store.db_path.with_suffix(".replacement")
        shutil.copyfile(store.db_path, replacement)
        replacement.replace(store.db_path)
        for argv in (onboard, clarify):
            refused = runner.invoke(cli, argv)
            assert refused.exit_code == 1, refused.output
            assert json.loads(refused.output)["reason_code"] == "BINDING_IDENTITY_MISMATCH"
            assert mission_id not in refused.output

    readonly = IntakeStore(root, _handoff_ledger_source=ledger_source)
    original = _snapshot_tree(store.db_path.parent)
    with pytest.raises(ContinuityStoreBindingError, match="只允许读取"):
        readonly.initialize(now.isoformat(), "synthetic")
    assert _snapshot_tree(store.db_path.parent) == original


@pytest.mark.parametrize(
    ("when", "change"),
    [("before", "move"), ("before", "replace"), ("after", "move"), ("after", "replace"),
     ("stable", "none"), ("fresh", "none")],
)
def test_team_handoff_keeps_ledger_shown_in_open_cockpit(
    tmp_path: Path, isolated_profile: Path, when: str, change: str,
) -> None:
    root = tmp_path / "team"
    pid, mission_id = "SW-2099-881", "ORIGINAL-FIXTURE-ORDER"
    _team_fixture_project(root, pid)
    store = IntakeStore(root)
    replacement = tmp_path / "empty.db"
    if when != "fresh":
        now = datetime.now(UTC)
        store.initialize(now.isoformat(), "synthetic")
        shutil.copyfile(store.db_path, replacement)
        _create_team_fixture_order(store, pid, mission_id, now)

    cockpit = PmCockpitService(root, store=store)
    snapshot = cockpit.snapshot()
    if when == "fresh":
        assert not snapshot.boards
    else:
        assert [card.mission_id for card in snapshot.boards[0].waiting] == [mission_id]
    store.close_read_snapshot()
    prefix = ["-w", str(root)]

    def change_ledger() -> None:
        store.db_path.rename(store.db_path.with_suffix(".moved"))
        if change == "replace":
            replacement.replace(store.db_path)

    if when == "before":
        change_ledger()
        cockpit.snapshot()  # A background refresh cannot redefine the original identity.
        store.close_read_snapshot()
        with pytest.raises(AgentOnboardError, match="原账本") as error:
            cockpit.build_agent_handoff(pid, cli_argv=prefix)
        assert error.value.reason_code == "TEAM_LEDGER_CHANGED"
        assert str(root) not in str(error.value) and mission_id not in str(error.value)
        return

    copied = cockpit.build_agent_handoff(pid, cli_argv=prefix)
    clarify, onboard = [json.loads(line) for line in copied["clipboard_text"].splitlines()
                        if line.startswith("[")]
    clarify[clarify.index("--objective") + 1] = "Verify the original synthetic order and read-only scope"
    clarify.extend(["--acceptance", "Existing order ID is preserved", "--scope", "fixture/README.md"])
    if when == "after":
        change_ledger()
    runner = CliRunner()
    for argv in (onboard, clarify):
        result = runner.invoke(cli, argv)
        assert result.exit_code == (1 if when == "after" else 0), result.output
        payload = json.loads(result.output)
        if when == "after":
            assert payload["reason_code"] == "BINDING_IDENTITY_MISMATCH"
            assert "zero_orders" not in payload and mission_id not in result.output
        elif argv is onboard:
            assert payload["zero_orders"] is (when == "fresh")
            assert (mission_id in result.output) is (when == "stable")
        else:
            assert payload["read_only"] is True and payload["validated_scope_paths"] == ["fixture/README.md"]
    if when == "fresh":
        assert not store.db_path.exists()


def test_runtime_locator_records_only_installation_and_fails_closed(
    tmp_path: Path, isolated_profile: Path
) -> None:
    with pytest.raises(RuntimeLocatorError, match="未找到本机驾驶舱运行时定位指针"):
        read_runtime_locator()

    written = record_runtime_locator()
    assert written == locator_path()
    assert written.is_file()
    assert written.resolve().is_relative_to(isolated_profile.resolve())

    data = read_runtime_locator()
    assert data["schema_version"] == LOCATOR_SCHEMA_VERSION
    assert set(data.keys()) == {
        "schema_version",
        "product_version",
        "executable",
        "cli_prefix",
        "recorded_at",
    }
    for forbidden in ("workspace_root", "project_id", "last_workspace"):
        assert forbidden not in data

    # Injecting any project/workspace field must fail closed.
    tampered = tmp_path / "tampered-locator.json"
    tampered.write_bytes(json.dumps({**data, "workspace_root": str(tmp_path)}).encode())
    with pytest.raises(RuntimeLocatorError, match="越界项目字段"):
        read_runtime_locator(path=tampered)

    # Stale moved executable must fail closed.
    fake_exe = tmp_path / "moved-cockpit" / "python.exe"
    fake_exe.parent.mkdir()
    fake_exe.write_bytes(b"placeholder")
    fake_cli = tmp_path / "moved-cockpit" / "trial_cli.py"
    fake_cli.write_bytes(b"# placeholder\n")
    record_runtime_locator(cli_prefix=(str(fake_exe), "-I", "-B", "-X", "utf8", str(fake_cli)))
    assert read_runtime_locator()["executable"] == str(fake_exe)

    fake_cli.unlink()
    with pytest.raises(RuntimeLocatorError, match="便携入口已不存在"):
        read_runtime_locator()

    fake_exe.unlink()
    with pytest.raises(RuntimeLocatorError, match="解释器已不存在"):
        read_runtime_locator()

    # Corrupt JSON must fail closed.
    written.write_bytes(b"{broken")
    with pytest.raises(RuntimeLocatorError, match="定位指针损坏"):
        read_runtime_locator()


def test_same_name_dual_personal_projects_isolated_zero_writes_no_network(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two separate personal folders with identical basename:
    onboarding A must never read B, write zero files (no continuity.db), make zero network calls,
    and reject cross-folder identity, moved-folder identity, and wrong-user profile access.
    """
    dir_a = tmp_path / "group_a" / "同名工程"
    dir_a.mkdir(parents=True)
    (dir_a / ".plc.json").write_bytes(json.dumps({"controller": "FX5U"}, ensure_ascii=False).encode())
    (dir_a / "README.md").write_bytes("# 同名工程 A\n".encode())
    register_personal_workspace(dir_a)

    dir_b = tmp_path / "group_b" / "同名工程"
    dir_b.mkdir(parents=True)
    (dir_b / "README.md").write_bytes("# 同名工程 B\n".encode())
    register_personal_workspace(dir_b)
    slot_b = personal_state_root(dir_b)
    assert slot_b is not None
    corrupt_db_b = slot_b / ".auto-pm" / "continuity.db"
    corrupt_db_b.parent.mkdir(parents=True, exist_ok=True)
    corrupt_db_b.write_bytes(b"corrupted-not-sqlite")

    before_a = _snapshot_tree(dir_a)
    before_b = _snapshot_tree(dir_b)
    before_profile = _snapshot_tree(isolated_profile)

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Read-only onboard must never spawn subprocess/network: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)

    runner = CliRunner()
    res = runner.invoke(cli, ["-w", str(dir_a), "agent", "onboard", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["read_only"] is True
    assert payload["zero_orders"] is True
    assert payload["stage"] == "zero_order"
    assert payload["next_action"] == "AWAIT_REQUIREMENT"
    assert payload["project"]["has_git"] is False
    assert payload["project"]["stack"] == "plc"
    assert payload["role"]["role_id"] == "product-pm"
    assert payload["role"]["selection_basis"] == "stage_zero_order_onboarding"
    assert payload["role"]["stack_execution_role"] == "plc-electrical-engineer"
    assert "README.md" in payload["suggested_docs"]
    assert ".plc.json" in payload["suggested_docs"]

    checks = {item["id"]: item for item in payload["checks"]}
    assert checks["project_binding"]["status"] == "pass"
    assert checks["git_isolation_readiness"]["status"] == "warn"
    assert checks["ledger_and_orders"]["status"] == "pass"
    assert checks["remote_gates"]["status"] == "unchecked"
    assert all("group_b" not in path for path in payload["read_set"])

    # Zero side effects anywhere on disk (no continuity.db created, no reports).
    assert _snapshot_tree(dir_a) == before_a
    assert _snapshot_tree(dir_b) == before_b
    assert _snapshot_tree(isolated_profile) == before_profile
    slot_a = personal_state_root(dir_a)
    assert slot_a is not None and not (slot_a / ".auto-pm" / "continuity.db").exists()

    from auto_pm.ui.personal_cockpit import _handoff_text

    unreadable = runner.invoke(cli, ["-w", str(dir_b), "agent", "onboard", "--json"])
    assert unreadable.exit_code == 1, unreadable.output
    damaged = json.loads(unreadable.output)
    assert damaged["ok"] is False and damaged["zero_orders"] is damaged["orders"]["zero_orders"] is None
    assert damaged["next_action"] == "RESOLVE_CONFLICTS" and not damaged["resume_pointers"]["missions"]
    assert "无法核验" in _handoff_text(damaged) and _snapshot_tree(isolated_profile) == before_profile

    identity_a = payload["project"]["binding_identity"]
    pid_a = payload["project"]["project_id"]

    # Passing A's binding identity against same-name directory B must be refused.
    res_cross = runner.invoke(
        cli,
        ["-w", str(dir_b), "agent", "onboard", "--expect-identity", identity_a, "--json"],
    )
    assert res_cross.exit_code == 1, res_cross.output
    cross_data = json.loads(res_cross.output)
    assert cross_data["ok"] is False
    assert "绑定身份与交接时不一致" in cross_data["reason"]

    # Explicit handoff identity mismatch when moving dir_a to another path must be refused.
    moved_a = tmp_path / "moved_group" / "同名工程"
    moved_a.parent.mkdir(parents=True)
    shutil.move(str(dir_a), str(moved_a))
    res_moved = runner.invoke(
        cli,
        [
            "-w",
            str(moved_a),
            "agent",
            "onboard",
            "--project-id",
            pid_a,
            "--expect-identity",
            identity_a,
            "--json",
        ],
    )
    assert res_moved.exit_code == 1, res_moved.output
    assert json.loads(res_moved.output)["ok"] is False

    # Move back and switch to a different OS user profile -> refused with zero writes.
    shutil.move(str(moved_a), str(dir_a))
    other_profile = tmp_path / "other_user_profile"
    other_profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(other_profile))
    res_other = runner.invoke(
        cli,
        ["-w", str(dir_a), "agent", "onboard", "--expect-identity", identity_a, "--json"],
    )
    assert res_other.exit_code == 1, res_other.output
    assert json.loads(res_other.output)["ok"] is False
    assert _snapshot_tree(other_profile) == {}
    assert _snapshot_tree(dir_a) == before_a


def test_multi_project_workspace_isolation_and_ambiguity_refusal(
    tmp_path: Path, isolated_profile: Path
) -> None:
    """In a multi-project workspace where sibling SW-2099-972 is missing/broken,
    omitting --project-id refuses ambiguity, while --project-id SW-2099-971 succeeds cleanly
    without reading sibling SW-2099-972 or writing any files.
    """
    ws = tmp_path / "multi-ws"
    proj_a = ws / "SW-2099-971"
    proj_a.mkdir(parents=True)
    (proj_a / ".copier-answers.yml").write_bytes(
        json.dumps(
            {
                "project_id": "SW-2099-971",
                "project_name": "Clean Python Project",
                "stack": "python",
                "business_line": "SW",
            },
            ensure_ascii=False,
        ).encode()
    )
    (proj_a / "README.md").write_bytes(b"# Clean Python Project\n")
    (proj_a / "pyproject.toml").write_bytes(b'[project]\nname = "clean"\nversion = "0.1.0"\n')

    reg = ws / REGISTRY
    reg.parent.mkdir(parents=True)
    reg.write_bytes(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {
                        "project_id": "SW-2099-971",
                        "project_root": "SW-2099-971",
                        "development_root": "SW-2099-971",
                    },
                    {
                        "project_id": "SW-2099-972",
                        "project_root": "MISSING-BROKEN-SIBLING",
                        "development_root": "MISSING-BROKEN-SIBLING",
                    },
                ],
            },
            ensure_ascii=False,
        ).encode()
    )
    before_ws = _snapshot_tree(ws)

    runner = CliRunner()
    ambiguous = runner.invoke(cli, ["-w", str(ws), "agent", "onboard", "--json"])
    assert ambiguous.exit_code == 1, ambiguous.output
    ambiguous_data = json.loads(ambiguous.output)
    assert ambiguous_data["ok"] is False
    assert "2 个已登记项目" in ambiguous_data["reason"]

    targeted = runner.invoke(
        cli, ["-w", str(ws), "agent", "onboard", "--project-id", "SW-2099-971", "--json"]
    )
    assert targeted.exit_code == 0, targeted.output
    data = json.loads(targeted.output)
    assert data["ok"] is True
    assert data["project"]["project_id"] == "SW-2099-971"
    assert data["stage"] == "zero_order"
    assert data["next_action"] == "AWAIT_REQUIREMENT"
    assert data["role"]["role_id"] == "product-pm"
    assert data["role"]["stack_execution_role"] == "fullstack-engineer"
    assert all("SW-2099-972" not in path and "MISSING-BROKEN-SIBLING" not in path for path in data["read_set"])
    assert _snapshot_tree(ws) == before_ws

    # Handoff builder also refuses empty project_id and never calls global snapshot.
    service = AgentOnboardService(ws, control_root=ws)
    with pytest.raises(AgentOnboardError, match="选择一个已登记项目"):
        service.build_handoff("", cli_argv=["python", "-m", "auto_pm"])
    handoff = service.build_handoff("SW-2099-971", cli_argv=["python", "-m", "auto_pm", "-w", str(ws)])
    assert handoff["project_id"] == "SW-2099-971"
    assert handoff["binding_identity"] == data["project"]["binding_identity"]
    assert "--personal-handoff" not in handoff["command"]
    assert _snapshot_tree(ws) == before_ws
    reg = ws / REGISTRY
    reg.unlink()
    missing = runner.invoke(cli, handoff["command"][3:])
    assert missing.exit_code == 1, missing.output
    assert "Workspace Registry 不存在" in json.loads(missing.output)["reason"]


def test_stage_and_confirmed_assignment_role_resolution_and_plan_hash_invalidation(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full stage-driven + confirmed-assignment role guidance, plan_hash invalidation,
    and zero runs/leases/worktrees before approval.
    """
    repo = tmp_path / "stage-repo"
    pid = "SW-2099-973"
    pin = "StageRolePin01"
    req_id = "REQ-STAGE-001"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")

    proj = repo / pid
    proj.mkdir()
    (proj / ".copier-answers.yml").write_bytes(
        json.dumps(
            {"project_id": pid, "project_name": "Stage Project", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        ).encode()
    )
    (proj / "pyproject.toml").write_bytes(b'[project]\nname = "stage"\nversion = "0.1.0"\n')
    (proj / "app.py").write_bytes(b"VALUE = 1\n")
    (proj / "test_app.py").write_bytes(
        b"from app import VALUE\n\n\ndef test_value() -> None:\n    assert VALUE == 2\n"
    )

    ApprovalProofService(repo).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    reg = repo / REGISTRY
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_bytes(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": pid, "project_root": pid, "development_root": pid}],
            },
            ensure_ascii=False,
        ).encode()
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init stage repo")
    _bind_synthetic_spec_vault(tmp_path)

    store = ContinuityStore(repo)
    store.initialize("2026-12-07T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("gemini")
    cred_file = tmp_path / "gemini.key"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=pin, destination=cred_file)

    onboard = AgentOnboardService(repo, control_root=repo)

    # 1. Zero-order stage -> product-pm (even though project stack is python).
    s0 = onboard.onboard(project_id=pid)
    assert s0["stage"] == "zero_order"
    assert s0["next_action"] == "AWAIT_REQUIREMENT"
    assert s0["role"]["role_id"] == "product-pm"
    assert s0["role"]["stack_execution_role"] == "fullstack-engineer"

    # 2. Raw note recorded -> clarification stage -> product-pm; still zero runs/leases/worktrees.
    DailyTriageService(repo).record(pid, "需要把 app.py 的 VALUE 调整为 2", request_id="REQ-NOTE-001")
    s1 = onboard.onboard(project_id=pid)
    assert s1["stage"] == "clarification"
    assert s1["next_action"] == "CLARIFY_OR_PREPARE_SCOPE"
    assert s1["role"]["role_id"] == "product-pm"
    assert not (repo / ".auto-pm" / "worktrees").exists()
    assert store.list_works(pid, include_terminal=True) == ()

    # 3. Pending scope card submitted -> scope_review -> product-pm; test plan_hash invalidation!
    runner = CliRunner()
    plan_args_base = [
        "-w",
        str(repo),
        "pm",
        "plan",
        "--project-id",
        pid,
        "--request-id",
        req_id,
        "--objective",
        "将 app.py 中的 VALUE 更新为 2",
        "--acceptance",
        "VALUE 等于 2 且 git diff --check 通过",
        "--kind",
        "iteration",
        "--scope",
        f"{pid}/app.py",
        "--scope",
        f"{pid}/test_app.py",
        "--declared-dirty",
        f"{pid}/app.py",
        "--non-goal",
        "不改其他项目文件",
        "--allowed-provider",
        "gemini",
        "--original-request",
        "将 app.py 中的 VALUE 更新为 2",
        "--safety-circuit",
        "否",
        "--check",
        "git -C {worktree} diff --check => 0",
        "--rollback",
        "恢复 app.py",
    ]
    p1 = runner.invoke(cli, [*plan_args_base, "--risk", "初版风险说明"])
    assert p1.exit_code == 0, p1.output
    hash_v1 = json.loads(p1.output)["plan_hash"]

    # Modifying any field (e.g., --risk) invalidates the previous plan_hash.
    p2 = runner.invoke(cli, [*plan_args_base, "--risk", "修订后风险说明"])
    assert p2.exit_code == 0, p2.output
    hash_v2 = json.loads(p2.output)["plan_hash"]
    assert hash_v2 != hash_v1

    # Before approval: zero works, zero runs, zero leases, no worktrees.
    assert store.list_works(pid, include_terminal=True) == ()
    assert not (repo / ".auto-pm" / "worktrees").exists()

    s2 = onboard.onboard(project_id=pid)
    assert s2["stage"] == "scope_review"
    assert s2["next_action"] == "AWAIT_SCOPE_APPROVAL"
    assert s2["role"]["role_id"] == "product-pm"

    # Approving with invalidated hash_v1 MUST fail!
    facade = PmFacadeService(repo)
    with pytest.raises(PmFacadeError):
        facade.approve_pending_planning_scope_card(
            req_id,
            expected_plan_hash=hash_v1,
            approver="",
            approval_evidence_ref="",
            approval_pin=pin,
        )
    assert store.list_works(pid, include_terminal=True) == ()
    assert not (repo / ".auto-pm" / "worktrees").exists()

    # 4. Approve with valid hash_v2, focus mission, claim on desk -> confirmed ExecutionIntent role!
    approved = facade.approve_pending_planning_scope_card(
        req_id,
        expected_plan_hash=hash_v2,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="批准后进入执行阶段",
        summary="聚焦合成任务",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    try:
        claimed = runner.invoke(
            cli, ["-w", str(repo), "agent", "desk", "claim", "--project-id", pid, "--request-id", req_id]
        )
        assert claimed.exit_code == 0, claimed.output
        claim_data = json.loads(claimed.output)
        assert claim_data["ok"] is True

        s3 = onboard.onboard(project_id=pid)
        assert s3["stage"] == "active_execution"
        assert s3["next_action"] == "RESUME_ACTIVE_MISSION"
        assert s3["role"]["role_id"] == "fullstack-engineer"
        assert s3["role"]["selection_basis"] == "confirmed_execution_intent"

        # 5. Edit in isolated worktree & submit -> acceptance_pending -> test-engineer!
        wt = Path(claim_data["workstation"])
        (wt / pid / "app.py").write_bytes(b"VALUE = 2\n")
        submitted = runner.invoke(
            cli, ["-w", str(repo), "agent", "desk", "submit", "--project-id", pid, "--request-id", req_id]
        )
        assert submitted.exit_code == 0, submitted.output
        assert json.loads(submitted.output)["ok"] is True
    finally:
        monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
        monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    s4 = onboard.onboard(project_id=pid)
    assert s4["stage"] == "acceptance_pending"
    assert s4["next_action"] == "AWAIT_HUMAN_ACCEPTANCE"
    assert s4["role"]["role_id"] == "test-engineer"
    assert s4["role"]["selection_basis"] == "stage_verification_review"


def test_dual_user_profiles_both_registered_cannot_cross_read_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When two distinct OS user profiles BOTH register the exact same checkout directory,
    their personal ledger slots share the same slot.name (checkout identity) but live under
    different profile roots. Handoff binding_identity MUST distinguish them, refuse cross-profile
    onboarding without reading the other profile's ledger, and clean up ephemeral read snapshots.
    """
    shared_dir = tmp_path / "共享目录工程"
    shared_dir.mkdir()
    (shared_dir / "README.md").write_bytes("# 共享目录工程\n".encode())
    (shared_dir / ".plc.json").write_bytes(json.dumps({"controller": "FX5U"}, ensure_ascii=False).encode())

    profile_a = tmp_path / "profile_a"
    profile_b = tmp_path / "profile_b"
    profile_a.mkdir()
    profile_b.mkdir()
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)

    def switch_profile(profile: Path) -> None:
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            monkeypatch.setenv(key, str(profile))

    runner = CliRunner()

    # Profile A registers shared_dir and records a private note in Profile A's personal ledger.
    switch_profile(profile_a)
    register_personal_workspace(shared_dir)
    slot_a = personal_state_root(shared_dir)
    assert slot_a is not None
    pid_a = f"LOCAL-{slot_a.name[:16].upper()}"
    DailyTriageService(shared_dir).record(pid_a, "PROFILE_A_PRIVATE_NOTE", request_id="REQ-PA-001")
    res_a = runner.invoke(cli, ["-w", str(shared_dir), "agent", "onboard", "--json"])
    assert res_a.exit_code == 0, res_a.output
    data_a = json.loads(res_a.output)
    identity_a = data_a["project"]["binding_identity"]
    assert data_a["read_boundary"]["mode"] == "ephemeral_temp_snapshot_cleaned"
    assert any("PROFILE_A_PRIVATE_NOTE" in n["title"] for n in data_a["orders"]["raw_notes"])
    assert str(profile_a) not in identity_a

    # Profile B ALSO registers the exact same shared_dir and records its own distinct personal note.
    switch_profile(profile_b)
    register_personal_workspace(shared_dir)
    slot_b = personal_state_root(shared_dir)
    assert slot_b is not None
    assert slot_b.name == slot_a.name and slot_b.resolve() != slot_a.resolve()
    pid_b = f"LOCAL-{slot_b.name[:16].upper()}"
    assert pid_b == pid_a
    DailyTriageService(shared_dir).record(pid_b, "PROFILE_B_SECRET_NOTE", request_id="REQ-PB-001")

    before_dir = _snapshot_tree(shared_dir)
    before_slot_b = _snapshot_tree(slot_b)
    before_temp_snaps = {
        p.name for p in Path(tempfile.gettempdir()).glob("auto-pm-continuity-read-*")
    }

    # Using Profile A's binding_identity inside Profile B MUST fail closed without reading Profile B's ledger.
    res_cross = runner.invoke(
        cli,
        ["-w", str(shared_dir), "agent", "onboard", "--expect-identity", identity_a, "--json"],
    )
    assert res_cross.exit_code == 1, res_cross.output
    cross_payload = json.loads(res_cross.output)
    assert cross_payload["ok"] is False
    assert "绑定身份与交接时不一致" in cross_payload["reason"]
    assert "PROFILE_B_SECRET_NOTE" not in res_cross.output

    # Profile B's own onboard succeeds with a distinct binding_identity, leaves source/DB untouched,
    # and cleans up its ephemeral temp read snapshot before returning.
    res_b = runner.invoke(cli, ["-w", str(shared_dir), "agent", "onboard", "--json"])
    assert res_b.exit_code == 0, res_b.output
    data_b = json.loads(res_b.output)
    assert data_b["project"]["binding_identity"] != identity_a
    assert data_b["read_boundary"]["mode"] == "ephemeral_temp_snapshot_cleaned"
    assert any("PROFILE_B_SECRET_NOTE" in n["title"] for n in data_b["orders"]["raw_notes"])
    assert not any("PROFILE_A_PRIVATE_NOTE" in n["title"] for n in data_b["orders"]["raw_notes"])
    assert _snapshot_tree(shared_dir) == before_dir
    assert _snapshot_tree(slot_b) == before_slot_b
    after_temp_snaps = {
        p.name for p in Path(tempfile.gettempdir()).glob("auto-pm-continuity-read-*")
    }
    assert after_temp_snaps <= before_temp_snaps


def test_end_to_end_vague_requirement_clarify_gate_before_scope_and_zero_execution(
    tmp_path: Path, isolated_profile: Path
) -> None:
    """Exercise the real CLI user path:
    onboard (AWAIT_REQUIREMENT) -> vague input blocked by `agent clarify` (ASK_CLARIFYING_QUESTIONS,
    zero writes/orders/worktrees) -> out-of-project scope rejected -> confirmed clear input passes
    `agent clarify` (SUBMIT_PENDING_SCOPE_CARD) -> `pm plan` pending scope card with zero Run/lease/
    worktree/file edits before approval.
    """
    repo = tmp_path / "clarify-e2e-repo"
    pid = "SW-2099-974"
    pin = "ClarifyGatePin01"
    req_id = "REQ-CLARIFY-001"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")

    proj = repo / pid
    proj.mkdir()
    (proj / ".copier-answers.yml").write_bytes(
        json.dumps(
            {"project_id": pid, "project_name": "Clarify Flow Project", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        ).encode()
    )
    (proj / "pyproject.toml").write_bytes(b'[project]\nname = "clarify"\nversion = "0.1.0"\n')
    (proj / "app.py").write_bytes(b"VALUE = 1\n")
    (proj / "test_app.py").write_bytes(b"def test_ok() -> None:\n    assert True\n")
    ApprovalProofService(repo).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    reg = repo / REGISTRY
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_bytes(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": pid, "project_root": pid, "development_root": pid}],
            },
            ensure_ascii=False,
        ).encode()
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init clarify repo")
    _bind_synthetic_spec_vault(tmp_path)
    store = ContinuityStore(repo)
    store.initialize("2026-12-07T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("gemini")

    runner = CliRunner()
    before_proj = _snapshot_tree(proj)
    before_profile = _snapshot_tree(isolated_profile)

    # 1. Onboard returns zero_order -> AWAIT_REQUIREMENT.
    ob = runner.invoke(cli, ["-w", str(repo), "agent", "onboard", "--project-id", pid, "--json"])
    assert ob.exit_code == 0, ob.output
    ob_data = json.loads(ob.output)
    assert ob_data["next_action"] == "AWAIT_REQUIREMENT"
    assert ob_data["protocol"]["clarify_gate_command"] == "agent clarify"
    identity = ob_data["project"]["binding_identity"]

    # 2. Vague user input ("优化一下") goes through real `agent clarify` -> MUST ask clarifying questions!
    vague_res = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "agent",
            "clarify",
            "--project-id",
            pid,
            "--expect-identity",
            identity,
            "--objective",
            "优化一下",
            "--json",
        ],
    )
    assert vague_res.exit_code == 0, vague_res.output
    vague_data = json.loads(vague_res.output)
    assert vague_data["ok"] is True
    assert vague_data["read_only"] is True
    assert vague_data["stage"] == "clarification_required"
    assert vague_data["next_action"] == "ASK_CLARIFYING_QUESTIONS"
    assert vague_data["ready_for_scope_draft"] is False
    assert len(vague_data["questions"]) >= 3
    # Zero orders, zero worktrees, zero profile/project writes after vague request!
    assert store.list_pending_planning_scope_cards(pid) == ()
    assert store.list_works(pid, include_terminal=True) == ()
    assert not (repo / ".auto-pm" / "worktrees").exists()
    assert _snapshot_tree(proj) == before_proj
    assert _snapshot_tree(isolated_profile) == before_profile

    # 3. Out-of-project scope path must also be blocked at `agent clarify`.
    escape_res = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "agent",
            "clarify",
            "--project-id",
            pid,
            "--expect-identity",
            identity,
            "--objective",
            "为 app.py 增加输入校验并返回明确错误",
            "--acceptance",
            "pytest -q 通过",
            "--scope",
            "../outside.py",
            "--json",
        ],
    )
    assert escape_res.exit_code == 0, escape_res.output
    escape_data = json.loads(escape_res.output)
    assert escape_data["ready_for_scope_draft"] is False
    assert escape_data["next_action"] == "ASK_CLARIFYING_QUESTIONS"
    assert any("越界" in q for q in escape_data["questions"])

    # 4. After user confirms concrete objective, acceptance, and in-project scope -> ready for scope draft.
    clear_res = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "agent",
            "clarify",
            "--project-id",
            pid,
            "--expect-identity",
            identity,
            "--objective",
            "为 app.py 增加输入校验并在测试中覆盖异常分支",
            "--acceptance",
            "pytest -q 通过且 git diff --check 为 0",
            "--scope",
            f"{pid}/app.py",
            "--scope",
            f"{pid}/test_app.py",
            "--json",
        ],
    )
    assert clear_res.exit_code == 0, clear_res.output
    clear_data = json.loads(clear_res.output)
    assert clear_data["ready_for_scope_draft"] is True
    assert clear_data["next_action"] == "SUBMIT_PENDING_SCOPE_CARD"
    assert clear_data["questions"] == []
    assert clear_data["validated_scope_paths"] == [f"{pid}/app.py", f"{pid}/test_app.py"]
    assert _snapshot_tree(proj) == before_proj

    # 5. Submit 7-field pending scope card -> still zero Work, Run, lease, worktree, or source-file edits!
    planned = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "pm",
            "plan",
            "--project-id",
            pid,
            "--request-id",
            req_id,
            "--objective",
            "为 app.py 增加输入校验并在测试中覆盖异常分支",
            "--acceptance",
            "pytest -q 通过且 git diff --check 为 0",
            "--kind",
            "iteration",
            "--scope",
            f"{pid}/app.py",
            "--scope",
            f"{pid}/test_app.py",
            "--declared-dirty",
            f"{pid}/app.py",
            "--risk",
            "局部接口校验变化",
            "--non-goal",
            "不改其他模块",
            "--allowed-provider",
            "gemini",
            "--original-request",
            "为 app.py 增加输入校验并在测试中覆盖异常分支",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复 app.py",
        ],
    )
    assert planned.exit_code == 0, planned.output
    ob_after = runner.invoke(cli, ["-w", str(repo), "agent", "onboard", "--project-id", pid, "--json"])
    assert ob_after.exit_code == 0, ob_after.output
    ob_after_data = json.loads(ob_after.output)
    assert ob_after_data["stage"] == "scope_review"
    assert ob_after_data["next_action"] == "AWAIT_SCOPE_APPROVAL"
    assert ob_after_data["role"]["role_id"] == "product-pm"
    assert store.list_works(pid, include_terminal=True) == ()
    assert not (repo / ".auto-pm" / "worktrees").exists()
    for code_file in ("app.py", "test_app.py", "pyproject.toml", ".copier-answers.yml"):
        assert _snapshot_tree(proj)[code_file] == before_proj[code_file]


_GUI_ONBOARD_SCRIPT = r"""
import json
import sys
import time
from pathlib import Path

workspace = Path(sys.argv[1]).resolve()
report_path = Path(sys.argv[2])
source_root = sys.argv[3] if len(sys.argv) > 3 else ""
if source_root:
    sys.path.insert(0, source_root)

from PySide6.QtCore import QCoreApplication, QObject, QTimer
from PySide6.QtGui import QGuiApplication

app = QGuiApplication(["agent-onboard-gui-probe"])
errors: list[BaseException] = []
result_holder: dict[str, object] = {}


def wait_until(predicate, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for QML condition")
        QCoreApplication.processEvents()
        time.sleep(0.02)


def exercise() -> None:
    try:
        wait_until(lambda: bool(app.topLevelWindows()))
        window = app.topLevelWindows()[0]
        btn = window.findChild(QObject, "copyProjectOnboardButton")
        assert btn is not None, "copyProjectOnboardButton not found in BossCockpitView"
        wait_until(lambda: bool(btn.property("enabled")))

        btn.clicked.emit()
        QCoreApplication.processEvents()

        clipboard = QGuiApplication.clipboard()
        assert clipboard is not None
        clip_text = clipboard.text()
        assert clip_text, "Clipboard empty after clicking copyProjectOnboardButton"

        receipt = window.findChild(QObject, "dailyReceipt")
        assert receipt is not None
        receipt_text = str(receipt.property("text"))
        assert "已复制项目" in receipt_text, receipt_text

        result_holder["clipboard_text"] = clip_text
        result_holder["receipt_text"] = receipt_text
        window.close()
    except BaseException as exc:
        errors.append(exc)
        app.quit()


watchdog = QTimer()
watchdog.setSingleShot(True)
watchdog.timeout.connect(lambda: (errors.append(AssertionError("GUI onboard probe timed out")), app.quit()))

try:
    QTimer.singleShot(300, exercise)
    watchdog.start(45_000)
    from auto_pm.ui.boss_qml_window import run_boss_cockpit

    exit_code = run_boss_cockpit(str(workspace), debug=True, control_root=str(workspace))
    assert exit_code in (None, 0), f"Unexpected GUI exit code: {exit_code}"
    if errors:
        raise errors[0]
finally:
    watchdog.stop()

report_path.write_text(json.dumps(result_holder, ensure_ascii=False), encoding="utf-8")
"""


def _child_env(profile: Path) -> tuple[dict[str, str], bool]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("AUTO_PM_", "CODEX_", "PYTHONHOME"))
    }
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
    )
    pkg_path = Path(auto_pm.__file__).resolve()
    installed = pkg_path.is_relative_to(Path(sys.prefix).resolve())
    if not installed:
        env["PYTHONPATH"] = str(pkg_path.parents[1])
    else:
        env.pop("PYTHONPATH", None)
    return env, installed


_GUI_DIALOG_DRIVER = r"""
from contextlib import contextmanager
from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox


@contextmanager
def expect_dialog(dialog_type, title, action):
    app = QApplication.instance()

    class Driver(QObject):
        seen = False
        failure = None

        def eventFilter(self, widget, event):
            if (not self.seen and event.type() == QEvent.Type.Show
                    and isinstance(widget, dialog_type) and widget.windowTitle() == title):
                self.seen = True
                QTimer.singleShot(0, lambda: self.dispatch(widget))
            return False

        def dispatch(self, widget):
            try:
                action(widget)
            except BaseException as error:
                self.failure = error
                widget.reject()

    driver = Driver()
    app.installEventFilter(driver)
    try:
        yield
    finally:
        app.removeEventFilter(driver)
    if driver.failure is not None:
        raise driver.failure
    assert driver.seen, f"Expected {dialog_type.__name__} to show with title {title!r}"


def answer_question(title, choice, trigger):
    def click(dialog):
        button = dialog.button(choice)
        assert button is not None and button.isEnabled()
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.Cancel)
        button.click()

    with expect_dialog(QMessageBox, title, click):
        trigger()
"""


_GUI_REBIND_SCRIPT = r"""
import sys
from pathlib import Path
import subprocess

project = Path(sys.argv[1])
scenario = sys.argv[2]
if len(sys.argv) > 3:
    sys.path.insert(0, sys.argv[3])

from PySide6.QtCore import QMetaObject, QTimer
from PySide6.QtWidgets import QPushButton
from auto_pm.infrastructure import personal_workspace
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit

if personal_workspace.has_git_boundary(project):
    assert all(marker.is_dir() and not any(marker.iterdir()) for parent in project.parents
               if (marker := parent / ".git").exists())
    personal_workspace.has_git_boundary = lambda path: (Path(path) / ".git").exists()

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
session = PersonalCockpit(project.with_name("demo"), lambda: None)
errors = []

def exercise():
    try:
        session.open_folder(project)
        original_bridge = session.bridge
        slot = personal_workspace.personal_state_root(project)
        if scenario == "external-init":
            subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
            try:
                session.open_folder(project)
            except personal_workspace.PersonalWorkspaceError:
                pass
            else:
                raise AssertionError("Same-folder open skipped the identity check")

        def recover(dialog, choice):
            button = dialog.findChild(QPushButton, "recoverGitBinding")
            assert button is not None
            answer_question("确认转为受管 Git 工程", choice, button.click)
            if choice == QMessageBox.StandardButton.Cancel:
                assert session.bridge is original_bridge
                assert not (slot / "managed-git").exists()
                assert (project / ".git").is_dir() == (scenario == "external-init")
                dialog.reject()
            else:
                assert session.bridge is not original_bridge
                assert personal_workspace.personal_state_root(project) == slot
                assert (project / ".git").is_dir()

        for choice in (QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes):
            window = session.engine.rootObjects()[0]
            from PySide6.QtCore import QObject
            button = window.findChild(QObject, "projectCenterButton")
            assert button is not None
            with expect_dialog(QDialog, "工程中心", lambda dialog: recover(dialog, choice)):
                assert QMetaObject.invokeMethod(button, "clicked")
                while session._choosing:
                    app.processEvents()
        assert shutdown_cockpit(session.engine, session.bridge)
    except BaseException as error:
        errors.append(error)
    finally:
        app.quit()

QTimer.singleShot(0, exercise)
app.exec()
if errors:
    raise errors[0]
"""


@pytest.mark.parametrize("scenario", ["external-init", "no-git"])
def test_portable_project_center_confirms_or_cancels_git_recovery(
    tmp_path: Path, isolated_profile: Path, scenario: str,
) -> None:
    folder = tmp_path / "合成便携恢复工程"
    folder.mkdir()
    script = tmp_path / "gui_git_rebind_probe.py"
    script.write_text(_GUI_DIALOG_DRIVER + _GUI_REBIND_SCRIPT, encoding="utf-8")
    env, installed = _child_env(isolated_profile)
    source_args = [] if installed else [str(Path(auto_pm.__file__).resolve().parents[1])]
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(folder), scenario, *source_args],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


_GUI_PROJECT_CENTER_SCRIPT = r"""
import subprocess
import sys
from pathlib import Path

base = Path(sys.argv[1])
if len(sys.argv) > 2:
    sys.path.insert(0, sys.argv[2])
from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit, QPushButton
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError, personal_state_root
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
session = PersonalCockpit(base / "demo", lambda: None)
left, right = [base / letter / "同名工程" for letter in ("a", "b")]
for folder in (left, right):
    folder.mkdir(parents=True)
    (folder / "note.txt").write_bytes(b"synthetic note")
subprocess.run(["git", "-C", str(right), "init", "-q"], check=True)
config = (right / ".git" / "config").read_bytes()
session.open_folder(left)
left_slot = personal_state_root(left)
def take_over(dialog, choice, title="确认打开已有工程"):
    dialog.findChild(QLineEdit).setText(str(right))
    answer_question(title, choice, dialog.findChild(QPushButton, "takeOverExistingProject").click)
    if choice == QMessageBox.StandardButton.Cancel:
        assert personal_state_root(right) is None
        dialog.reject()

def pick(dialog, folder):
    picker = dialog.findChild(QComboBox, "registeredProjects")
    index = next(i for i in range(1, picker.count()) if picker.itemData(i).folder == folder)
    picker.setCurrentIndex(index)

def switch(dialog, folder, *, replace=False):
    pick(dialog, folder)
    moved = folder.with_name("moved")
    if replace:
        folder.rename(moved)
    try:
        dialog.findChild(QPushButton, "switchRegisteredProject").click()
        if replace:
            assert session.workspace == left
            assert "切换失败" in dialog.findChild(QLabel, "projectCenterStatus").text()
            dialog.reject()
    finally:
        if replace:
            moved.rename(folder)

def detach(dialog, choice):
    pick(dialog, right)
    answer_question("确认解除接管", choice, dialog.findChild(QPushButton, "detachRegisteredProject").click)
    if choice == QMessageBox.StandardButton.Yes:
        assert "已解除接管" in dialog.findChild(QLabel, "projectCenterStatus").text()
    dialog.reject()

def center(action):
    with expect_dialog(QDialog, "工程中心", action):
        return session.choose_folder()

assert not center(lambda dlg: take_over(dlg, QMessageBox.StandardButton.Cancel))
assert session.workspace == left
assert center(lambda dlg: take_over(dlg, QMessageBox.StandardButton.Yes))
assert session.workspace == right
right_slot = personal_state_root(right)
assert left_slot != right_slot
assert center(lambda dlg: switch(dlg, left))
assert not center(lambda dlg: switch(dlg, right, replace=True))
assert not center(lambda dlg: detach(dlg, QMessageBox.StandardButton.Cancel))
assert personal_state_root(right) == right_slot
assert not center(lambda dlg: detach(dlg, QMessageBox.StandardButton.Yes))
assert session.workspace == left
try:
    personal_state_root(right)
except PersonalWorkspaceError:
    pass
else:
    raise AssertionError("Detached project still resolves")
assert center(lambda dlg: take_over(dlg, QMessageBox.StandardButton.Yes, "重新接管此工程？"))
assert personal_state_root(right) == right_slot
assert (right / ".git" / "config").read_bytes() == config
assert (right / "note.txt").read_bytes() == b"synthetic note"
assert shutdown_cockpit(session.engine, session.bridge)
"""


def test_portable_project_center_switch_takeover_and_detach_same_name_projects(
    tmp_path: Path, isolated_profile: Path,
) -> None:
    script = tmp_path / "gui_project_center.py"
    script.write_text(_GUI_DIALOG_DRIVER + _GUI_PROJECT_CENTER_SCRIPT, encoding="utf-8")
    env, installed = _child_env(isolated_profile)
    source_args = [] if installed else [str(Path(auto_pm.__file__).resolve().parents[1])]
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(tmp_path), *source_args],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


_GUI_DETACHED_REBIND_SCRIPT = r"""
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

base = Path(sys.argv[1])
route, kind, order = sys.argv[2:5]
if len(sys.argv) > 5:
    sys.path.insert(0, sys.argv[5])
from click.testing import CliRunner
from PySide6.QtWidgets import QComboBox, QFileDialog, QLabel, QLineEdit, QPushButton
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.local_project_registration import register_local_folder
from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure import personal_workspace
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.cli.__main__ import cli
from auto_pm.ui.personal_cockpit import PersonalCockpit

workspace = base / "合成解除恢复工程"
project = workspace if kind == "root" else workspace / "child"
project.mkdir(parents=True)
(project / "note.txt").write_bytes(b"synthetic note")
if personal_workspace.has_git_boundary(project):
    assert all(marker.is_dir() and not any(marker.iterdir()) for parent in project.parents
               if (marker := parent / ".git").exists())
    personal_workspace.has_git_boundary = lambda path: (Path(path) / ".git").exists()

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
session = PersonalCockpit(base / "demo", lambda: None)
slot = personal_workspace.register_personal_workspace(workspace)
pid = (f"LOCAL-{slot.name[:16].upper()}" if kind == "root"
       else register_local_folder(workspace, project).project_id)
registration = slot if kind == "root" else slot / "local-projects" / pid
draft = PlanningDraft.from_intent(PmIntent(request_id="REQ-GUI-RECOVERY", subject_project_id=pid,
    objective="Read the original draft", acceptance_criteria=("Original request ID survives",)))
store = ContinuityStore(workspace)
store.create_planning_draft(draft)
before = store.db_path.read_bytes()
old = AgentOnboardService(workspace).build_handoff(pid, cli_argv=[])["command"]
runner = CliRunner()
assert runner.invoke(cli, ["-w", str(workspace), *old]).exit_code == 0
def git_init():
    subprocess.run(["git", "-C", str(project), "init", "-q", "-b", "main"], check=True)

if order == "init-first":
    git_init()

def pick(dialog, folder):
    picker = dialog.findChild(QComboBox, "registeredProjects")
    index = next(i for i in range(1, picker.count()) if picker.itemData(i).folder == folder)
    picker.setCurrentIndex(index)
    return picker

def center(action):
    with expect_dialog(QDialog, "工程中心", action):
        return session.choose_folder()

def detach(dialog):
    pick(dialog, project)
    answer_question("确认解除接管", QMessageBox.StandardButton.Yes,
                    dialog.findChild(QPushButton, "detachRegisteredProject").click)
    dialog.reject()

assert not center(detach)
assert session.workspace is None
if order == "detach-first":
    git_init()
config = (project / ".git" / "config").read_bytes()
assert runner.invoke(cli, ["-w", str(workspace), *old]).exit_code != 0

def target(dialog):
    if route == "selected":
        pick(dialog, project)
    elif route == "typed":
        if kind == "child":
            pick(dialog, workspace)  # The path takes precedence over the stale selection.
        dialog.findChild(QLineEdit).setText(str(project))
    else:
        QFileDialog.getExistingDirectory = lambda *args: str(project)
        next(button for button in dialog.findChildren(QPushButton) if button.text() == "选择目录…").click()

def pending(dialog):
    target(dialog)
    picker = dialog.findChild(QComboBox, "registeredProjects")
    assert picker.currentData().folder == project
    assert "原登记待恢复" in picker.currentText()
    recover = dialog.findChild(QPushButton, "recoverGitBinding")
    submit = dialog.findChild(QPushButton, "takeOverExistingProject")
    assert recover.isEnabled() and recover.text() == "恢复原绑定…"
    assert not submit.isEnabled()
    submit.click()
    assert session.workspace is None and not (registration / "managed-git").exists()
    if route == "selected" and kind == "root":
        session.bridge = Mock()
        session.bridge.pending_tasks.return_value = True
        try:
            recover.click()
            assert "仍在处理任务" in dialog.findChild(QLabel, "projectCenterStatus").text()
        finally:
            session.bridge = None
    answer_question("确认恢复原绑定", QMessageBox.StandardButton.Cancel, recover.click)
    assert not (registration / "managed-git").exists()
    assert (registration / "detached").exists()
    assert recover.isEnabled() and not submit.isEnabled()
    if route == "typed":
        other = base / "another-project"
        other.mkdir()
        entry = dialog.findChild(QLineEdit)
        entry.setText(str(other))
        assert picker.currentData() is None
        assert submit.isEnabled() and recover.text() == "转为受管 Git 工程…"
        answer_question("确认打开已有工程", QMessageBox.StandardButton.Cancel, submit.click)
        assert personal_state_root(other) is None
        entry.setText(str(project))
        assert picker.currentData().folder == project and not submit.isEnabled()
    dialog.reject()

assert not center(pending)

def recover(dialog):
    target(dialog)
    answer_question("确认恢复原绑定", QMessageBox.StandardButton.Yes,
                    dialog.findChild(QPushButton, "recoverGitBinding").click)
    assert "绑定已恢复，仍未接管" in dialog.findChild(QLabel, "projectCenterStatus").text()
    assert session.workspace is None
    assert (registration / "managed-git").exists() and (registration / "detached").exists()
    dialog.reject()

assert not center(recover)
assert runner.invoke(cli, ["-w", str(workspace), *old]).exit_code != 0
assert store.db_path.read_bytes() == before
# Recreate the launcher with its persistent profile between the confirmations.
session = PersonalCockpit(base / "demo", lambda: None)
title = "重新接管此工程？" if kind == "root" else "重新接管此子工程？"

def second_confirmation(dialog):
    target(dialog)
    picker = dialog.findChild(QComboBox, "registeredProjects")
    assert picker.currentData().folder == project and "绑定已恢复，仍未接管" in picker.currentText()
    recover = dialog.findChild(QPushButton, "recoverGitBinding")
    submit = dialog.findChild(QPushButton, "takeOverExistingProject")
    if kind == "root":
        assert not recover.isEnabled() and recover.text() == "恢复原绑定…（已完成）"
        assert submit.isEnabled()
        return submit
    assert recover.isEnabled() and recover.text() == "重新接管子工程…"
    assert not submit.isEnabled()
    return recover

def bound(dialog):
    answer_question(title, QMessageBox.StandardButton.Cancel, second_confirmation(dialog).click)
    assert (registration / "detached").exists() and (registration / "managed-git").exists()
    assert session.workspace is None
    dialog.reject()

assert not center(bound)

def unavailable(dialog):
    target(dialog)
    picker = dialog.findChild(QComboBox, "registeredProjects")
    assert "原绑定不可用" in picker.currentText()
    assert "无法核验" in dialog.findChild(QLabel, "projectCenterDetail").text()
    assert not dialog.findChild(QPushButton, "recoverGitBinding").isEnabled()
    assert not dialog.findChild(QPushButton, "takeOverExistingProject").isEnabled()
    assert (registration / "detached").exists()
    dialog.reject()

git_dir = project / ".git"
moved_git = base / "saved-git"
git_dir.rename(moved_git)
try:
    assert not center(unavailable)
finally:
    moved_git.rename(git_dir)
assert session.workspace is None and (registration / "detached").exists()
assert runner.invoke(cli, ["-w", str(workspace), *old]).exit_code != 0

def retake(dialog):
    answer_question(title, QMessageBox.StandardButton.Yes, second_confirmation(dialog).click)

assert center(retake)
assert session.workspace == workspace
assert personal_state_root(workspace) == slot
if kind == "child":
    assert personal_state_root(project) is None
assert runner.invoke(cli, ["-w", str(workspace), *old]).exit_code != 0
new = AgentOnboardService(workspace).build_handoff(pid, cli_argv=[])["command"]
report = runner.invoke(cli, ["-w", str(workspace), *new])
assert report.exit_code == 0, report.output
assert ContinuityStore(workspace).get_planning_draft(draft.request_id) == draft
assert store.db_path.read_bytes() == before
assert not (registration / "detached").exists()
assert (project / ".git" / "config").read_bytes() == config
assert (project / "note.txt").read_bytes() == b"synthetic note"
assert shutdown_cockpit(session.engine, session.bridge)
"""


@pytest.mark.parametrize(("route", "kind", "order"), [
    ("selected", "root", "detach-first"),
    ("typed", "root", "init-first"),
    ("browse", "root", "detach-first"),
    ("selected", "child", "detach-first"),
    ("typed", "child", "init-first"),
    ("browse", "child", "detach-first"),
])
def test_portable_project_center_detached_recovery_needs_two_confirmations(
    tmp_path: Path, isolated_profile: Path, route: str, kind: str, order: str,
) -> None:
    script = tmp_path / "gui_detached_rebind.py"
    script.write_text(_GUI_DIALOG_DRIVER + _GUI_DETACHED_REBIND_SCRIPT, encoding="utf-8")
    env, installed = _child_env(isolated_profile)
    source_args = [] if installed else [str(Path(auto_pm.__file__).resolve().parents[1])]
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(tmp_path), route, kind, order, *source_args],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


_GUI_SPEC_VAULT_SCRIPT = r"""
import json
import sys
from pathlib import Path

project, vault = map(Path, sys.argv[1:3])
if len(sys.argv) > 3:
    sys.path.insert(0, sys.argv[3])
from click.testing import CliRunner
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QComboBox, QFileDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.cli.__main__ import cli
from auto_pm.ui.personal_cockpit import PersonalCockpit

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
session = PersonalCockpit(project.with_name("sample-demo"), lambda: None)
session.open_folder(project)
original = {p.relative_to(project): p.read_bytes() for p in project.iterdir()}
destination = project.with_name("created-projects")
destination.mkdir()
errors = []

def report(command="onboard", *extra):
    result = CliRunner().invoke(cli, ["-w", str(project), "agent", command, "--json", *extra])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert str(vault) not in result.output and "synthetic private body" not in result.output
    return data

def open_plc_wizard(center, create_project):
    def fill():
        wizard = app.activeModalWidget()
        try:
            chooser = wizard.findChild(QComboBox, "newProjectType")
            assert chooser.currentIndex() == 0
            chooser.setCurrentIndex(2)
            for field in wizard.findChildren(QLineEdit):
                field.setText("Synthetic PLC" if field.accessibleName() == "工程名称" else str(destination))
            create = next(button for button in wizard.findChildren(QPushButton) if button.text() == "创建并打开")
            descriptions = [label.text() for label in wizard.findChildren(QLabel)]
            assert any("plc-starter" in text for text in descriptions)
            assert create.isEnabled() == create_project
            if create_project:
                assert any("PLC-901 3.1" in text and str(destination) in text for text in descriptions)
                create.click()
            else:
                assert any("PLC 新建要求已核验" in text for text in descriptions)
                assert not list(destination.iterdir())
                wizard.reject()
        except BaseException as error:
            errors.append(error)
            wizard.reject()
            center.reject()
    QTimer.singleShot(40, fill)
    center.findChild(QPushButton, "createTypedProject").click()

def exercise():
    dialog = app.activeModalWidget()
    try:
        spec = dialog.findChild(QPlainTextEdit, "projectCenterSpecifications")
        handoff = dialog.findChild(QPlainTextEdit, "projectCenterHandoff")
        assert "未绑定规范库" in spec.toPlainText()
        assert "只读体检，等需求" in handoff.toPlainText()
        assert report()["specifications"]["source_status"] == "unbound"
        open_plc_wizard(dialog, False)
        before_vault = {p.name: p.read_bytes() for p in vault.iterdir()}

        def accept_vault():
            box = app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                errors.append(AssertionError("Missing spec-vault confirmation"))
                dialog.reject()
                return
            box.button(QMessageBox.StandardButton.Yes).click()

        QFileDialog.getExistingDirectory = lambda *args, **kwargs: str(vault)
        QTimer.singleShot(40, accept_vault)
        dialog.findChild(QPushButton, "bindProjectSpecVault").click()
        verified = report()
        assert verified["specifications"]["verification"] == "verified"
        item, = verified["specifications"]["applicable"]
        assert item["spec_id"] == "PY-901" and item["version"] == "2.3"
        assert "HAND-901" in [item["spec_id"] for item in verified["handoff_specifications"]["applicable"]]
        for value in ("外部只读规范库", verified["specifications"]["source_id"], "PY-901", "2.3"):
            assert value in spec.toPlainText()
        assert {p.name: p.read_bytes() for p in vault.iterdir()} == before_vault
        clarify_args = ["--objective", "Update the synthetic application value", "--acceptance", "VALUE is 2",
                        "--scope", "app.py"]
        assert report("clarify", *clarify_args)["ready_for_scope_draft"]

        moved = vault.with_name("temporarily unplugged")
        vault.rename(moved)
        try:
            dialog.findChild(QPushButton, "refreshProjectChecks").click()
            unavailable = report()
            assert unavailable["specifications"]["source_status"] == "unreadable"
            assert unavailable["specifications"]["verification"] == "unverified"
            assert "不可读" in spec.toPlainText() and "2.3" not in spec.toPlainText()
            assert "只读体检，等需求" in handoff.toPlainText()
            assert report("clarify", *clarify_args)["next_action"] == "REVIEW_SCOPE_SPECIFICATIONS"
        finally:
            moved.rename(vault)
        assert {p.relative_to(project): p.read_bytes() for p in project.iterdir()} == original
        assert not ContinuityStore(project).db_path.exists()
    except BaseException as error:
        errors.append(error)
    finally:
        dialog.reject()

QTimer.singleShot(60, exercise)
assert not session.choose_folder()
if errors:
    raise errors[0]
QTimer.singleShot(60, lambda: open_plc_wizard(app.activeModalWidget(), True))
assert session.choose_folder()
if errors:
    raise errors[0]
created, = list(destination.iterdir())
assert created == session.workspace
assert (created / ".plc.json").is_file() and not (created / "main.py").exists()
assert "standard-project" in (created / ".copier-answers.yml").read_text(encoding="utf-8")
assert shutdown_cockpit(session.engine, session.bridge)
"""


def test_project_center_and_cli_share_readonly_specification_facts_and_downgrade(
    tmp_path: Path, isolated_profile: Path,
) -> None:
    folder = tmp_path / "synthetic-project"
    folder.mkdir()
    (folder / ".copier-answers.yml").write_text(
        "stack: python\nproject_id: SW-2099-543\nproject_name: Synthetic\nbusiness_line: SW\n", encoding="utf-8",
    )
    (folder / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    vault = tmp_path / "synthetic read-only source"
    vault.mkdir()
    registry: dict[str, dict[str, str]] = {}
    for spec_id, domain, version in (("PY-901", "python", "2.3"), ("HAND-901", "handoff", "1.2"), ("PLC-901", "plc", "3.1")):
        name = f"{spec_id}.md"
        (vault / name).write_text(
            f"---\nspec_id: {spec_id}\nversion: '{version}'\n---\nsynthetic private body\n", encoding="utf-8",
        )
        registry[spec_id] = {"domain": domain, "lifecycle": "active", "canonical_path": name, "version": version}
    (vault / "spec_registry.json").write_text(json.dumps({"specs": registry}), encoding="utf-8")
    script = tmp_path / "gui_spec_vault.py"
    script.write_text(_GUI_SPEC_VAULT_SCRIPT, encoding="utf-8")
    env, installed = _child_env(isolated_profile)
    source_args = [] if installed else [str(Path(auto_pm.__file__).resolve().parents[1])]
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(folder), str(vault), *source_args],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_real_qml_gui_copy_project_onboard_button_and_cli_roundtrip(
    tmp_path: Path, isolated_profile: Path
) -> None:
    """Click the real QML button on a zero-order non-Git personal folder,
    verify runtime-locator.json contains only installation fields,
    and run the copied CLI handoff command with zero disk writes.
    """
    folder = tmp_path / "普通零工单项目"
    folder.mkdir()
    (folder / ".plc.json").write_bytes(json.dumps({"controller": "FX5U"}, ensure_ascii=False).encode())
    (folder / "README.md").write_bytes("# 普通零工单项目\n".encode())
    register_personal_workspace(folder)

    before_folder = _snapshot_tree(folder)
    script = tmp_path / "gui_onboard_probe.py"
    script.write_text(_GUI_ONBOARD_SCRIPT, encoding="utf-8")
    report = tmp_path / "gui-onboard-report.json"
    env, installed = _child_env(isolated_profile)
    pkg_path = Path(auto_pm.__file__).resolve()
    source_root = "" if installed else str(pkg_path.parents[1])

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(folder), str(report), source_root],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    gui_result = json.loads(report.read_text(encoding="utf-8"))
    clip_text = str(gui_result["clipboard_text"])
    assert '"clarify"' in clip_text and "ASK_CLARIFYING_QUESTIONS" in clip_text
    argv = json.loads(clip_text.strip().splitlines()[-1])
    assert isinstance(argv, list) and "onboard" in argv and "--expect-identity" in argv
    assert "-I" in argv

    # GUI startup wrote runtime-locator.json with installation fields only (no project/workspace memory).
    locator_data = read_runtime_locator()
    assert locator_data["schema_version"] == LOCATOR_SCHEMA_VERSION
    assert "workspace_root" not in locator_data and "project_id" not in locator_data

    # Run the copied onboarding command: in installed-wheel mode, execute unmodified argv directly;
    # in local source checkout (including Windows embeddable ._pth), inject source_root before invoking cli.
    if installed:
        run_argv = list(argv)
    else:
        cli_tail = argv[argv.index("--workspace") :]
        run_argv = [
            sys.executable,
            "-X",
            "utf8",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from auto_pm.ui.cli.__main__ import cli; cli.main(args=sys.argv[2:], standalone_mode=True)",
            source_root,
            *cli_tail,
        ]
    cli_proc = subprocess.run(
        run_argv,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    assert cli_proc.returncode == 0, f"STDOUT:\n{cli_proc.stdout}\nSTDERR:\n{cli_proc.stderr}"
    onboard_data = json.loads(cli_proc.stdout)
    assert onboard_data["ok"] is True
    assert onboard_data["read_only"] is True
    assert onboard_data["read_boundary"]["mode"] == "no_ledger_zero_io"
    assert onboard_data["zero_orders"] is True
    assert onboard_data["stage"] == "zero_order"
    assert onboard_data["next_action"] == "AWAIT_REQUIREMENT"
    assert onboard_data["role"]["role_id"] == "product-pm"
    assert onboard_data["project"]["has_git"] is False

    # The engineering folder itself remained completely untouched (no .git, no .auto-pm, zero writes).
    assert _snapshot_tree(folder) == before_folder
