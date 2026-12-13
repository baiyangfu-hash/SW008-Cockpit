"""Ordinary manual orders: receipt boundary, read-only reports and original permissions."""

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_agent_onboard import _bind_synthetic_spec_vault, _git, _snapshot_tree
from test_agent_onboard import isolated_profile as isolated_profile
from test_agent_onboard import plain_synthetic_path as plain_synthetic_path
from test_m2_desk_handoff import PID, PIN
from test_m2_desk_handoff import workspace as workspace

from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.worktree_policy_service import (
    WorktreePolicyError,
    WorktreePolicyService,
)
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.desk_store import DeskStore
from auto_pm.ui.cli.__main__ import cli

REQ = "REQ-CLAIM-ORDINARY"


def invoke(root, *args, status=0):
    result = CliRunner().invoke(cli, ["-w", str(root), *args], catch_exceptions=False)
    assert result.exit_code == status, result.output
    return result.output


def personal(tmp_path, stack):
    root = tmp_path / "single"
    root.mkdir()
    name = "sample.py" if stack == "python" else "review.md"
    (root / name).write_bytes(b"VALUE = 1\n")
    (root / ".copier-answers.yml").write_text(
        f"project_id: SW-2099-034\nproject_name: Synthetic\nstack: {stack}\nbusiness_line: SW\n",
        encoding="utf-8",
    )
    _git(root, "init", "-q", "-b", "main")
    ApprovalProofService(root).write_working_keys([make_key("Synthetic owner", PIN, n=1024)])
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=Synthetic",
        "-c",
        "user.email=synthetic@example.invalid",
        "commit",
        "-qm",
        "sample",
    )
    opened = json.loads(invoke(root, "studio", "open"))
    ContinuityStore(root).initialize("2026-01-01T00:00:00Z", "fixture")
    AgentRegistryService(root).register("gemini")
    _bind_synthetic_spec_vault(tmp_path)
    return root, opened["project_id"], name


def plan(root, pid, path, status=0, domain=()):
    return invoke(
        root,
        "pm",
        "plan",
        "--project-id",
        pid,
        "--request-id",
        REQ,
        "--objective",
        "Review sample",
        "--acceptance",
        "Check value",
        "--kind",
        "iteration",
        "--scope",
        path,
        "--declared-dirty",
        path,
        "--risk",
        "value",
        "--non-goal",
        "network",
        "--allowed-provider",
        "gemini",
        "--original-request",
        "Review sample",
        "--safety-circuit",
        "否",
        "--check",
        "git -C {worktree} diff --check => 0",
        "--rollback",
        "Restore sample",
        *domain,
        status=status,
    )


def ledger(store):
    db = store.db_path
    return {p.name: p.read_bytes() for p in db.parent.glob(db.name + "*")}


def test_ordinary_unknown(tmp_path, isolated_profile, plain_synthetic_path):
    root, pid, path = personal(tmp_path, "unknown")
    assert (
        json.loads(invoke(root, "agent", "onboard", "--project-id", pid, "--json"))["project"][
            "stack"
        ]
        == "unknown"
    )
    assert "无法从项目技术栈推断技术领域" in plan(root, pid, path, 1)
    assert "规范注册表缺少有效领域: plc" in plan(root, pid, path, 1, ("--domain", "SPEC"))
    store = ContinuityStore(root)
    assert not store.list_works(pid, include_terminal=True)


@pytest.mark.parametrize("kind", ["personal", "team"])
def test_manual_claim_receipt(
    kind, tmp_path, monkeypatch, isolated_profile, plain_synthetic_path, request
):
    if kind == "personal":
        root, pid, path = personal(tmp_path, "python")
    else:
        root, pid, path = request.getfixturevalue("workspace"), PID, f"{PID}/sample.py"
    store = ContinuityStore(root)
    cred = tmp_path / "agent.key"
    DeskCredentialStore(root).issue_to_file("gemini", pin=PIN, destination=cred)
    draft = json.loads(plan(root, pid, path))

    def login(env):
        # Match the isolated synthetic provider session in test_m2b_desk.
        for key in list(os.environ):
            if key.upper().startswith("CODEX_") or key == "AUTO_PM_DESK_CREDENTIAL":
                env.delenv(key)
        env.setenv("AUTO_PM_AGENT", "gemini")
        env.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred))

    def desk(action="claim", status=0):
        return json.loads(
            invoke(
                root,
                "agent",
                "desk",
                action,
                "--project-id",
                pid,
                "--request-id",
                REQ,
                status=status,
            )
        )

    with monkeypatch.context() as agent:
        login(agent)
        before = ledger(store)
        assert "没有这张已批准的工单" in desk(status=1)["reason"]
        assert before == ledger(store)
        assert not store.list_works(pid, include_terminal=True)

    approved = PmFacadeService(root).approve_pending_planning_scope_card(
        REQ,
        expected_plan_hash=draft["plan_hash"],
        approver="",
        approval_evidence_ref="",
        approval_pin=PIN,
    )
    MissionSwitchService(root).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="Synthetic",
        summary="Synthetic",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=PIN,
    )
    login(monkeypatch)
    work = store.get_work(approved.work_id)
    mission = store.get_mission(approved.mission_id)
    assert work.state.value == "READY" and mission.state.value == "ACTIVE"
    assert work.authorization_ref == approved.decision_id
    operation = "desk:" + approved.mission_id

    def report():
        snap = _snapshot_tree(tmp_path)
        cmd = ("agent", "onboard", "--project-id", pid)
        raw = json.loads(invoke(root, *cmd, "--json"))
        human = invoke(root, *cmd)
        md = invoke(root, *cmd, "--report")
        assert snap == _snapshot_tree(tmp_path)
        assert all(f"## §{i} " in md for i in range(13))
        (row,) = raw["resume_pointers"]["missions"]
        assert row["request_id"] == REQ and row["mission_id"] == approved.mission_id
        for text in (human, md):
            assert text.count("下一步：") == 1 and REQ in text and approved.mission_id in text
            assert "体检未完成" not in text and "零工单" not in text
        return raw, row, (human, md)

    def pending(point):
        assert (
            store.get_work(work.work_id) == work
            and store.get_mission(mission.mission_id) == mission
        )
        runs = store.list_runs(work.work_id, include_terminal=True)
        intent = store.get_execution_intent(operation)
        assert (intent is None) == (point == "first")
        assert len(runs) == int(point == "ready")
        raw, row, texts = report()
        assert raw["stage"] == "mission_waiting"
        assert raw["next_action"] == ("CLAIM_ORDER" if point == "first" else "RETRY_ORIGINAL_CLAIM")
        assert row["run_id"] == (runs[0].run_id if runs else "")
        assert row["workstation_path"] == (runs[0].worktree_path if runs else "")
        for text in texts:
            assert row["workstation_status"] in text
            assert not any(
                bad in text for bad in ("进行中", "运行中", "正在运行", "RUNNING", "交接可核验")
            )
            if runs:
                assert runs[0].state.value == "READY" and Path(runs[0].worktree_path).is_dir()
                assert runs[0].run_id in text and runs[0].worktree_path in text and "READY" in text
            elif intent:
                assert (
                    intent.receipt.worktree_path not in text and intent.receipt.run_id not in text
                )
        return runs

    pending("first")

    def interrupt(*args, **kwargs):
        raise WorktreePolicyError("synthetic allocation stop")

    with monkeypatch.context() as stop:
        stop.setattr(WorktreePolicyService, "materialize", interrupt)
        assert "synthetic allocation stop" in desk(status=1)["reason"]
    pending("intent")

    append = DeskStore._append_event
    observed = []

    def fail_after_both(conn, aggregate, event, *args, **kwargs):
        append(conn, aggregate, event, *args, **kwargs)
        if event == "DESK_WORK_ORDER_CLAIMED":
            observed.append(
                (
                    store._get_work(conn, work.work_id).state.value,
                    store._get_run(conn, aggregate).state.value,
                )
            )
            raise ContinuityStoreError("synthetic rollback")

    with monkeypatch.context() as stop:
        stop.setattr(DeskStore, "_append_event", staticmethod(fail_after_both))
        assert "synthetic rollback" in desk(status=1)["reason"]
    assert observed == [("IN_PROGRESS", "RUNNING")]
    (ready,) = pending("ready")
    assert not store.aggregate_has_event("run", ready.run_id, "DESK_WORK_ORDER_CLAIMED")
    key = f"pm-execute:{mission.mission_id}:work-v{work.version}"
    assert store.work_transition_for_key(key) is None

    station = Path(ready.worktree_path)
    moved = station.with_name(station.name + "-missing")
    station.rename(moved)
    try:
        _, row, texts = report()
        assert row["resume_action"] == "REVIEW_HANDOFF_EVIDENCE" and not row["workstation_path"]
        assert all(str(station) not in t and "原工位不存在" in t for t in texts)
    finally:
        moved.rename(station)
    receipt = desk()
    assert receipt["run_id"] == ready.run_id and receipt["run_state"] == "RUNNING"
    started = store.get_work(work.work_id)
    run = store.get_run(ready.run_id)
    assert started.version == work.version + 1 and started.state.value == "IN_PROGRESS"
    assert run.version == ready.version + 1 and run.state.value == "RUNNING"
    assert store.work_transition_for_key(key)[0] == work.work_id
    assert store.aggregate_has_event("run", ready.run_id, "DESK_WORK_ORDER_CLAIMED")
    again = desk()
    assert again["run_id"] == ready.run_id
    assert store.get_work(work.work_id) == started and store.list_runs(
        work.work_id, include_terminal=True
    ) == (run,)
    assert report()[0]["stage"] == "active_execution"
    print(
        kind,
        "unapproved refused, first -> intent -> READY (transaction rolled back) -> station unavailable -> original Run claimed twice",
    )
