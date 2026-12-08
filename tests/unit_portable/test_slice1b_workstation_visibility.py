"""Portable & installed-wheel acceptance tests for Slice 1B:
cross-conversation continuity, single isolated Run + QML GUI restart readback,
no-Git worktree failure zero-write refusal, 4 worktree/lease refusals preserving workspace,
and 3-state separation (submitted/QC-blocked vs QC-passed awaiting human acceptance vs accepted).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.agent_worktree_service import (
    AgentWorktreeError,
    AgentWorktreeService,
    StationLeasedError,
    StationRefusedError,
)
from auto_pm.application.core.approval_proof_service import (
    ApprovalProofService,
    HumanProofReadiness,
    make_key,
)
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.worktree_policy_service import (
    WorktreePolicyError,
    WorktreePolicyService,
)
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli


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


def _git(repo: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG"}
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return proc.stdout.strip()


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


def _init_project_repo(tmp_path: Path, *, pid: str, pin: str) -> Path:
    repo = tmp_path / "s1b-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")
    (repo / ".gitignore").write_bytes(b".auto-pm/\n__pycache__/\n.pytest_cache/\n")

    proj = repo / pid
    proj.mkdir()
    (proj / ".copier-answers.yml").write_bytes(
        json.dumps(
            {"project_id": pid, "project_name": "Slice 1B Project", "stack": "python", "business_line": "SW"},
            ensure_ascii=False,
        ).encode()
    )
    (proj / "pyproject.toml").write_bytes(b'[project]\nname = "s1b"\nversion = "0.1.0"\n')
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
    _git(repo, "commit", "-m", "init slice 1b project")
    _bind_synthetic_spec_vault(tmp_path)
    ContinuityStore(repo).initialize("2026-12-08T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("gemini")
    return repo


_GUI_READBACK_SCRIPT = r"""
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

app = QGuiApplication(["slice1b-gui-readback"])
errors: list[BaseException] = []
observed: dict[str, object] = {}


def wait_until(predicate, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for QML workstation card")
        QCoreApplication.processEvents()
        time.sleep(0.02)


def exercise() -> None:
    try:
        wait_until(lambda: bool(app.topLevelWindows()))
        window = app.topLevelWindows()[0]

        def texts(name: str) -> list[str]:
            return [
                str(obj.property("text"))
                for obj in window.findChildren(QObject, name)
                if bool(obj.property("visible")) and str(obj.property("text"))
            ]

        wait_until(lambda: bool(texts("boardCardRunId")) and bool(texts("boardCardWorkstationPath")))
        observed["statuses"] = texts("boardCardWorkstationStatus")
        observed["run_ids"] = texts("boardCardRunId")
        observed["paths"] = texts("boardCardWorkstationPath")
        window.close()
    except BaseException as exc:
        errors.append(exc)
        app.quit()


watchdog = QTimer()
watchdog.setSingleShot(True)
watchdog.timeout.connect(lambda: (errors.append(AssertionError("GUI readback timed out")), app.quit()))

try:
    QTimer.singleShot(300, exercise)
    watchdog.start(45_000)
    from auto_pm.ui.boss_qml_window import run_boss_cockpit

    rc = run_boss_cockpit(str(workspace), debug=True, control_root=str(workspace))
    assert rc in (None, 0), f"Unexpected GUI exit code: {rc}"
    if errors:
        raise errors[0]
finally:
    watchdog.stop()

report_path.write_text(json.dumps(observed, ensure_ascii=False), encoding="utf-8")
"""


def _run_gui_readback(tmp_path: Path, profile: Path, repo: Path, tag: str) -> dict[str, Any]:
    script = tmp_path / "gui_readback_probe.py"
    script.write_text(_GUI_READBACK_SCRIPT, encoding="utf-8")
    report = tmp_path / f"gui-readback-{tag}.json"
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
    source_root = "" if installed else str(pkg_path.parents[1])
    if not installed:
        env["PYTHONPATH"] = source_root
    else:
        env.pop("PYTHONPATH", None)

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), str(repo), str(report), source_root],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    parsed: dict[str, Any] = json.loads(report.read_text(encoding="utf-8"))
    return parsed


def test_cross_conversation_resume_single_run_gui_restart_and_three_states(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove end-to-end:
    1. Cross-conversation resume pointers for pending scope card and active mission;
    2. Approved order starts with `待领单`, claim creates ONLY ONE isolated Run (`工位已开`);
    3. Two separate real offscreen QML GUI launches (restart readback) show identical workstation status/run_id/path;
    4. Three distinct states: failing QC submit stays unaccepted -> passing QC reaches `品控已通过，待人工签收`
       -> owner accept transitions to `已人工签收`.
    """
    pid = "SW-2099-981"
    pin = "Slice1BPin01"
    req_id = "REQ-S1B-001"
    repo = _init_project_repo(tmp_path, pid=pid, pin=pin)
    cred_file = tmp_path / "gemini.key"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=pin, destination=cred_file)

    runner = CliRunner()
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
            "把 app.py 的 VALUE 更新为 2 并验证隔离工位可见性",
            "--acceptance",
            "pytest 通过且 VALUE 为 2",
            "--kind",
            "iteration",
            "--scope",
            f"{pid}/app.py",
            "--scope",
            f"{pid}/test_app.py",
            "--declared-dirty",
            f"{pid}/app.py",
            "--risk",
            "常量更新风险可控",
            "--non-goal",
            "不改其他项目",
            "--allowed-provider",
            "gemini",
            "--original-request",
            "把 app.py 的 VALUE 更新为 2 并验证隔离工位可见性",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复 app.py",
        ],
    )
    assert planned.exit_code == 0, planned.output
    plan_hash = json.loads(planned.output)["plan_hash"]

    # Fresh Conversation #2 reads back exact pending scope card resume pointer without creating duplicates.
    conv2 = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    assert conv2["stage"] == "scope_review"
    assert conv2["resume_pointers"]["pending_scope_cards"][0]["request_id"] == req_id
    assert conv2["resume_pointers"]["pending_scope_cards"][0]["plan_hash"] == plan_hash

    approved = PmFacadeService(repo).approve_pending_planning_scope_card(
        req_id,
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="批准后进入执行",
        summary="首次聚焦",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    # Before claim: cockpit board shows `待领单` with empty run_id / workstation_path.
    cockpit = PmCockpitService(repo)
    board_before = cockpit.snapshot().boards[0]
    card_before = board_before.active[0]
    assert card_before.workstation_status == "待领单"
    assert card_before.run_id == ""
    assert card_before.workstation_path == ""

    def invoke_desk(action: str) -> Any:
        monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
        monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
        try:
            return runner.invoke(
                cli,
                ["-w", str(repo), "agent", "desk", action, "--project-id", pid, "--request-id", req_id],
            )
        finally:
            monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
            monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # Interrupted claim after intent reservation (before worktree materialization / Run creation):
    # must NOT report `工位已开` or publish the nonexistent reserved path/run_id as a resume target.
    with monkeypatch.context() as interrupted:
        def fail_materialize(self: Any, plan: Any) -> Any:
            raise WorktreePolicyError("模拟工位建立前中断")

        interrupted.setattr(WorktreePolicyService, "materialize", fail_materialize)
        interrupted_res = invoke_desk("claim")
        assert interrupted_res.exit_code != 0, interrupted_res.output
    reserved = ContinuityStore(repo).get_execution_intent("desk:" + approved.mission_id)
    assert reserved is not None
    assert ContinuityStore(repo).list_runs(approved.work_id, include_terminal=True) == ()
    assert not Path(reserved.receipt.worktree_path).exists()

    card_incomplete = cockpit.snapshot().boards[0].active[0]
    assert card_incomplete.workstation_status == "领单未完成，请沿原单重试领取"
    assert card_incomplete.run_id == ""
    assert card_incomplete.workstation_path == ""
    assert card_incomplete.workstation_owner == "manual:gemini"

    conv_incomplete = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    assert conv_incomplete["next_action"] == "RETRY_ORIGINAL_CLAIM"
    incomplete_m = conv_incomplete["resume_pointers"]["missions"][0]
    assert incomplete_m["workstation_status"] == "领单未完成，请沿原单重试领取"
    assert incomplete_m["resume_action"] == "RETRY_CLAIM"
    assert incomplete_m["run_id"] == ""
    assert incomplete_m["workstation_path"] == ""

    # Retrying the original claim completes materialization and produces EXACTLY ONE isolated Run.
    claim_res = invoke_desk("claim")
    assert claim_res.exit_code == 0, claim_res.output
    claim_data = json.loads(claim_res.output)
    run_id = claim_data["run_id"]
    station = Path(claim_data["workstation"])
    assert station.is_dir() and station.resolve() != repo.resolve()
    runs = ContinuityStore(repo).list_runs(approved.work_id, include_terminal=True)
    assert len(runs) == 1 and runs[0].run_id == run_id

    # Cockpit snapshot + Conversation #3 onboard both project authoritative workstation visibility.
    card_claimed = cockpit.snapshot().boards[0].active[0]
    assert card_claimed.workstation_status == "工位已开"
    assert card_claimed.run_id == run_id
    assert Path(card_claimed.workstation_path).resolve() == station.resolve()
    assert card_claimed.workstation_owner == "manual:gemini"

    conv3 = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    assert conv3["next_action"] == "RESUME_ACTIVE_MISSION"
    resume_m = conv3["resume_pointers"]["missions"][0]
    assert resume_m["mission_id"] == approved.mission_id
    assert resume_m["run_id"] == run_id
    assert Path(resume_m["workstation_path"]).resolve() == station.resolve()
    assert resume_m["workstation_status"] == "工位已开"
    assert resume_m["resume_action"] == "RESUME_WORKSTATION"

    # Real QML GUI Process #1 -> close -> Process #2 restart must read back the exact same workstation info!
    gui1 = _run_gui_readback(tmp_path, isolated_profile, repo, "run1")
    gui2 = _run_gui_readback(tmp_path, isolated_profile, repo, "run2")
    for gui in (gui1, gui2):
        assert any("工位已开" in s for s in gui["statuses"]), gui
        assert any(run_id in r for r in gui["run_ids"]), gui
        assert any(station.name in p for p in gui["paths"]), gui
    assert gui1 == gui2

    # Three-state separation:
    # (1) Failing QC submission moves Run -> VERIFYING while keeping Mission ACTIVE:
    #     must distinguish rejected/pending QC from `工位已开` AND from `品控已通过，待人工签收`
    #     across both cockpit snapshot and cross-conversation onboard.
    (station / pid / "app.py").write_bytes(b"VALUE = 999\n")
    bad_submit = invoke_desk("submit")
    assert bad_submit.exit_code != 0, bad_submit.output
    card_after_bad = cockpit.snapshot().boards[0].active[0]
    assert card_after_bad.workstation_status == "已交件，独立品控未通过／待复核"
    assert card_after_bad.acceptance_pending is False
    conv_after_bad = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    assert conv_after_bad["resume_pointers"]["missions"][0]["workstation_status"] == "已交件，独立品控未通过／待复核"

    # (2) Passing QC submission reaches `品控已通过，待人工签收`.
    (station / pid / "app.py").write_bytes(b"VALUE = 2\n")
    ok_submit = invoke_desk("submit")
    assert ok_submit.exit_code == 0, ok_submit.output
    board_waiting = cockpit.snapshot().boards[0]
    card_waiting = board_waiting.waiting[0]
    assert card_waiting.workstation_status == "品控已通过，待人工签收"
    assert card_waiting.acceptance_pending is True
    assert card_waiting.can_accept is True
    assert card_waiting.run_id == run_id
    conv_waiting = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    assert conv_waiting["resume_pointers"]["missions"][0]["workstation_status"] == "品控已通过，待人工签收"

    # (2a) Signing-policy outage (proof.status == BLOCKED) must block signing WITHOUT downgrading
    #      current passed QC evidence to `已交件，待品控复核`.
    with monkeypatch.context() as blocked_signing:
        blocked_signing.setattr(
            ApprovalProofService,
            "cockpit_readiness",
            lambda self: HumanProofReadiness(
                status="BLOCKED",
                reason="审批暂不可用（模拟测试）。",
                issue="LOCAL_POLICY",
            ),
        )
        card_blocked_sign = cockpit.snapshot().boards[0].waiting[0]
        assert card_blocked_sign.can_accept is False
        assert card_blocked_sign.workstation_status == "品控已通过，待人工签收"

    # (2b) Mutating workstation files AFTER passing QC must invalidate stale evidence in BOTH
    #      cockpit snapshot AND fresh cross-conversation onboard (never report ready for acceptance).
    (station / pid / "app.py").write_bytes(b"VALUE = 3\n")
    card_stale = cockpit.snapshot().boards[0].waiting[0]
    assert card_stale.workstation_status == "已交件，待品控复核"
    assert card_stale.can_accept is False
    conv_stale = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    assert conv_stale["resume_pointers"]["missions"][0]["workstation_status"] == "已交件，待品控复核"

    # Restore exact verified content -> evidence becomes current again and owner acceptance succeeds.
    (station / pid / "app.py").write_bytes(b"VALUE = 2\n")
    assert cockpit.snapshot().boards[0].waiting[0].workstation_status == "品控已通过，待人工签收"
    assert (
        AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)["resume_pointers"]["missions"][0][
            "workstation_status"
        ]
        == "品控已通过，待人工签收"
    )

    # (3) Owner acceptance transitions to `已人工签收`, preserving its own run_id & workstation_path.
    PmFacadeService(repo).accept(approved.mission_id, approval_pin=pin)
    board_closed = cockpit.snapshot().boards[0]
    assert board_closed.closed[0].workstation_status == "已人工签收"
    assert board_closed.closed[0].run_id == run_id
    assert Path(board_closed.closed[0].workstation_path).resolve() == station.resolve()


def test_newest_run_wins_and_closed_mission_never_borrows_active_workstation(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression coverage for authoritative run selection and mission isolation:
    1. When an older FAILED run is replaced by a newer RUNNING run on the same Work,
       both PmCockpitService and AgentOnboardService must select the newest run (never oldest).
    2. When an older accepted/closed mission is displayed alongside a newer active mission,
       the closed mission's card must resolve strictly from its own root_work_id and NEVER
       borrow the active mission's run_id or workstation_path.
    """
    pid = "SW-2099-983"
    pin = "Slice1BIsoPin01"
    repo = _init_project_repo(tmp_path, pid=pid, pin=pin)
    (repo / pid / "extra.py").write_bytes(b"EXTRA = 1\n")
    _git(repo, "add", f"{pid}/extra.py")
    _git(repo, "commit", "-m", "add extra.py for second mission")

    cred_file = tmp_path / "gemini-iso.key"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=pin, destination=cred_file)
    runner = CliRunner()

    def plan_approve_focus(req_id: str, dirty_rel: str, objective: str) -> Any:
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
                objective,
                "--acceptance",
                "pytest 通过",
                "--kind",
                "iteration",
                "--scope",
                dirty_rel,
                "--scope",
                f"{pid}/test_app.py",
                "--declared-dirty",
                dirty_rel,
                "--risk",
                "低风险",
                "--non-goal",
                "不改其他模块",
                "--allowed-provider",
                "gemini",
                "--original-request",
                objective,
                "--safety-circuit",
                "否",
                "--check",
                "git -C {worktree} diff --check => 0",
                "--rollback",
                "恢复修改文件",
            ],
        )
        assert planned.exit_code == 0, planned.output
        plan_hash = json.loads(planned.output)["plan_hash"]
        approved = PmFacadeService(repo).approve_pending_planning_scope_card(
            req_id,
            expected_plan_hash=plan_hash,
            approver="",
            approval_evidence_ref="",
            approval_pin=pin,
        )
        MissionSwitchService(repo).switch(
            project_id=pid,
            to_mission_id=approved.mission_id,
            reason=f"聚焦 {req_id}",
            summary="切换聚焦",
            as_owner="",
            approval_evidence_ref="",
            approval_pin=pin,
        )
        return approved

    def invoke_desk(req_id: str, action: str) -> Any:
        monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
        monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
        try:
            return runner.invoke(
                cli,
                ["-w", str(repo), "agent", "desk", action, "--project-id", pid, "--request-id", req_id],
            )
        finally:
            monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
            monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # 1. Mission A completes and is accepted (its terminal Work is omitted from `_snapshot_facts`).
    m1 = plan_approve_focus("REQ-S1B-M1", f"{pid}/app.py", "完成任务一并签收")
    claim1 = invoke_desk("REQ-S1B-M1", "claim")
    assert claim1.exit_code == 0, claim1.output
    data1 = json.loads(claim1.output)
    run1_id = data1["run_id"]
    station1 = Path(data1["workstation"])
    (station1 / pid / "app.py").write_bytes(b"VALUE = 2\n")
    submit1 = invoke_desk("REQ-S1B-M1", "submit")
    assert submit1.exit_code == 0, submit1.output
    PmFacadeService(repo).accept(m1.mission_id, approval_pin=pin)

    # 2. Mission B becomes active and claims its own workstation.
    m2 = plan_approve_focus("REQ-S1B-M2", f"{pid}/extra.py", "开启任务二并检验最新运行选择")
    claim2 = invoke_desk("REQ-S1B-M2", "claim")
    assert claim2.exit_code == 0, claim2.output
    data2 = json.loads(claim2.output)
    run2_id = data2["run_id"]
    station2 = Path(data2["workstation"])
    assert run2_id != run1_id and station2.resolve() != station1.resolve()

    # Insert an older FAILED run under Mission B's Work so list_runs() returns [run2(RUNNING), run_old(FAILED)].
    store = ContinuityStore(repo)
    old_run_id = "RUN-OLD-FAILED-001"
    old_station = str((tmp_path / "obsolete-failed-worktree").resolve())
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur_row = conn.execute("SELECT * FROM run_items WHERE run_id = ?", (run2_id,)).fetchone()
        assert cur_row is not None
        cols = list(cur_row.keys())
        values = dict(cur_row)
        values["run_id"] = old_run_id
        values["state"] = "FAILED"
        values["worktree_path"] = old_station
        values["created_at"] = "2020-01-01T00:00:00+00:00"
        values["updated_at"] = "2020-01-01T00:00:00+00:00"
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO run_items ({', '.join(cols)}) VALUES ({placeholders})",
            tuple(values[col] for col in cols),
        )
        conn.commit()

    ordered_runs = store.list_runs(m2.work_id, include_terminal=True)
    assert [r.run_id for r in ordered_runs] == [run2_id, old_run_id]

    # Cockpit snapshot & onboard MUST both pick the newest active run2_id, NEVER old_run_id.
    board = PmCockpitService(repo).snapshot().boards[0]
    active_card = board.active[0]
    assert active_card.mission_id == m2.mission_id
    assert active_card.run_id == run2_id
    assert Path(active_card.workstation_path).resolve() == station2.resolve()
    assert active_card.workstation_status == "工位已开"

    onboard = AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)
    active_resume = next(row for row in onboard["resume_pointers"]["missions"] if row["mission_id"] == m2.mission_id)
    assert active_resume["run_id"] == run2_id
    assert Path(active_resume["workstation_path"]).resolve() == station2.resolve()
    assert active_resume["workstation_status"] == "工位已开"

    # Closed Mission A MUST strictly display its OWN run1_id & station1, NEVER borrowing Mission B's run2_id/station2.
    closed_card = next(card for card in board.closed if card.mission_id == m1.mission_id)
    assert closed_card.workstation_status == "已人工签收"
    assert closed_card.run_id == run1_id
    assert Path(closed_card.workstation_path).resolve() == station1.resolve()
    assert closed_card.run_id != run2_id
    assert Path(closed_card.workstation_path).resolve() != station2.resolve()

    # Model-driven Run fallback (no matching `desk:<mission_id>` intent) must preserve canonical `codex:<model>`
    # owner identity without double-prefixing `codex:codex:<model>` in BOTH cockpit and onboard.
    model_run_id = "RUN-MODEL-OWNER-001"
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        cur_row = conn.execute("SELECT * FROM run_items WHERE run_id = ?", (run2_id,)).fetchone()
        assert cur_row is not None
        cols = list(cur_row.keys())
        values = dict(cur_row)
        values["run_id"] = model_run_id
        values["adapter"] = "codex"
        values["executor_id"] = "codex:synthetic-model"
        values["state"] = "RUNNING"
        values["created_at"] = "2099-01-01T00:00:00+00:00"
        values["updated_at"] = "2099-01-01T00:00:00+00:00"
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO run_items ({', '.join(cols)}) VALUES ({placeholders})",
            tuple(values[col] for col in cols),
        )
        conn.commit()
    board_owner = PmCockpitService(repo).snapshot().boards[0].active[0]
    assert board_owner.run_id == model_run_id
    assert board_owner.workstation_owner == "codex:synthetic-model"
    onboard_owner = next(
        row
        for row in AgentOnboardService(repo, control_root=repo).onboard(project_id=pid)["resume_pointers"]["missions"]
        if row["mission_id"] == m2.mission_id
    )
    assert onboard_owner["run_id"] == model_run_id
    assert onboard_owner["workstation_owner"] == "codex:synthetic-model"


def test_no_git_worktree_failure_never_writes_to_main_project(
    tmp_path: Path, isolated_profile: Path
) -> None:
    """Opening an isolated worktree on a non-Git folder MUST fail closed with zero writes to main project."""
    plain = tmp_path / "普通无Git目录"
    plain.mkdir()
    (plain / "README.md").write_bytes("# 普通无Git目录\n".encode())
    (plain / "app.py").write_bytes(b"VALUE = 1\n")
    register_personal_workspace(plain)

    before = _snapshot_tree(plain)
    with pytest.raises(AgentWorktreeError):
        AgentWorktreeService(plain).open("gemini", "S1B-NOGIT", fetch=False)
    assert _snapshot_tree(plain) == before
    assert not (plain / ".git").exists()
    assert not (plain / ".auto-pm").exists()


def test_four_worktree_and_lease_refusals_preserve_workspace_and_explain_reason(
    tmp_path: Path, isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify all four refusal categories preserve the workstation intact with clear reasons:
    1. Dirty uncommitted file;
    2. Unpushed local commit;
    3. Another holder attempting to close;
    4. Active unexpired Run lease on close + expired lease refusal on renewal.
    """
    pid = "SW-2099-982"
    pin = "Slice1BRefusal01"
    req_id = "REQ-S1B-REFUSE"
    repo = _init_project_repo(tmp_path, pid=pid, pin=pin)
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")

    # Open a roster station owned by gemini.
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    wt_svc = AgentWorktreeService(repo)
    station = wt_svc.open("gemini", "S1B-GUARD", fetch=False)
    assert station.path.is_dir()

    # 1. Dirty file refusal preserves the dirty file.
    dirty_file = station.path / "uncommitted_work.txt"
    dirty_file.write_bytes(b"important-local-work\n")
    with pytest.raises(StationRefusedError, match="未提交的改动"):
        wt_svc.close("gemini", fetch=False)
    assert dirty_file.is_file() and dirty_file.read_bytes() == b"important-local-work\n"

    # 2. Unpushed commit refusal preserves the commit and station.
    _git(station.path, "add", "uncommitted_work.txt")
    _git(station.path, "commit", "-m", "local unpushed commit")
    commit_sha = _git(station.path, "rev-parse", "HEAD")
    with pytest.raises(StationRefusedError, match="还没并进 main"):
        wt_svc.close("gemini", fetch=False)
    assert station.path.is_dir()
    assert _git(station.path, "rev-parse", "HEAD") == commit_sha

    # 3. Another holder attempting to close gemini's station is refused and preserves station.
    monkeypatch.setenv("AUTO_PM_AGENT", "codex")
    with pytest.raises(StationRefusedError, match="不能收 gemini 的工位"):
        wt_svc.close("gemini", fetch=False)
    assert station.path.is_dir() and dirty_file.is_file()
    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)

    # 4a. Unexpired Run lease refuses closing/reclaiming the claimed desk workstation.
    cred_file = tmp_path / "gemini-refusal.key"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=pin, destination=cred_file)
    runner = CliRunner()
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
            "验证活动租约与过期租约保护",
            "--acceptance",
            "pytest 通过",
            "--kind",
            "iteration",
            "--scope",
            f"{pid}/app.py",
            "--scope",
            f"{pid}/test_app.py",
            "--declared-dirty",
            f"{pid}/app.py",
            "--risk",
            "低风险",
            "--non-goal",
            "不改其他模块",
            "--allowed-provider",
            "gemini",
            "--original-request",
            "验证活动租约与过期租约保护",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复 app.py",
        ],
    )
    assert planned.exit_code == 0, planned.output
    plan_hash = json.loads(planned.output)["plan_hash"]
    approved = PmFacadeService(repo).approve_pending_planning_scope_card(
        req_id,
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="验证租约保护",
        summary="聚焦",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    claimed = runner.invoke(
        cli,
        ["-w", str(repo), "agent", "desk", "claim", "--project-id", pid, "--request-id", req_id],
    )
    assert claimed.exit_code == 0, claimed.output
    claim_data = json.loads(claimed.output)
    desk_wt = Path(claim_data["workstation"])
    desk_run_id = claim_data["run_id"]
    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
    monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # Attempting to reclaim the leased desk workstation while Run lease is unexpired MUST raise StationLeasedError!
    with pytest.raises(StationLeasedError, match="未过期的 Run 租约"):
        wt_svc._require_no_live_lease(desk_wt)
    assert desk_wt.is_dir()

    # 4b. Expired lease refuses renewal with clear error and preserves desk workstation files intact!
    store = ContinuityStore(repo)
    lease = store.get_lease(desk_run_id)
    sentinel = desk_wt / pid / "app.py"
    sentinel.write_bytes(b"VALUE = 42\n")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE execution_leases SET expires_at = ? WHERE run_id = ?",
            ("2020-01-01T00:00:00+00:00", desk_run_id),
        )
        conn.commit()
    with pytest.raises(ContinuityStoreError, match="lease 已过期"):
        store.renew_lease(
            run_id=desk_run_id,
            owner_id=lease.owner_id,
            lease_token=lease.lease_token,
            lease_seconds=300,
            idempotency_key="renew-expired-test",
        )
    assert sentinel.is_file() and sentinel.read_bytes() == b"VALUE = 42\n"
