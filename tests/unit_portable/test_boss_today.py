"""Verify read-only boss daily briefing (`pm today`) and packaged top attention QML wiring."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.boss_today_service import BossTodayService
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.execution_adapter_service import ExecutionDispatchService
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitError, PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeService
from auto_pm.contracts.intake import (
    Disposition,
    IntakeClassification,
    IntakeKind,
    TriageTicket,
)
from auto_pm.contracts.pm_facade import PlanningApprovalResult
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def isolated_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return tmp_path


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    ).stdout


def _init_personal_git_repo(root: Path, *, pin: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "notes.txt").write_text("baseline\n", encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname="synthetic"\nversion="0.0.1"\n', encoding="utf-8")
    (root / "a.txt").write_text("a0\n", encoding="utf-8")
    (root / "b.txt").write_text("b0\n", encoding="utf-8")
    (root / "c.txt").write_text("c0\n", encoding="utf-8")
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    (specs / "std.md").write_text("# Synthetic Spec\n", encoding="utf-8")
    (specs / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    key: {
                        "domain": key,
                        "lifecycle": "stable",
                        "version": "1.0.0",
                        "canonical_path": specs.name + "/std.md",
                    }
                    for key in ("python", "plc")
                }
            }
        ),
        encoding="utf-8",
    )
    ApprovalProofService(root).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=Synthetic",
        "-c",
        "user.email=synthetic@example.invalid",
        "commit",
        "-qm",
        "baseline",
    )


def _init_registered_studio(root: Path, *, pid: str, pin: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    proj = root / pid
    proj.mkdir()
    (proj / ".copier-answers.yml").write_text(
        json.dumps({"project_id": pid, "project_name": pid, "stack": "python", "business_line": "SW"}),
        encoding="utf-8",
    )
    (proj / "pyproject.toml").write_text('[project]\nname="synthetic"\nversion="0.0.1"\n', encoding="utf-8")
    (proj / "a.txt").write_bytes(b"a0\n")
    (proj / "b.txt").write_bytes(b"b0\n")
    (proj / "c.txt").write_bytes(b"c0\n")
    reg = root / REGISTRY
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": pid, "project_root": pid, "development_root": pid}],
            }
        ),
        encoding="utf-8",
    )
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    (specs / "std.md").write_text("# Synthetic Spec\n", encoding="utf-8")
    (specs / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    key: {
                        "domain": key,
                        "lifecycle": "stable",
                        "version": "1.0.0",
                        "canonical_path": specs.name + "/std.md",
                    }
                    for key in ("python", "plc")
                }
            }
        ),
        encoding="utf-8",
    )
    ApprovalProofService(root).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=Synthetic",
        "-c",
        "user.email=synthetic@example.invalid",
        "commit",
        "-qm",
        "baseline",
    )


def _plan_and_approve_doc_order(
    runner: CliRunner,
    repo: Path,
    pid: str,
    pin: str,
    request_id: str,
    rel_file: str,
    objective: str,
) -> PlanningApprovalResult:
    plan_res = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "pm",
            "plan",
            "--project-id",
            pid,
            "--request-id",
            request_id,
            "--objective",
            objective,
            "--acceptance",
            "文档差异检查通过",
            "--kind",
            "iteration",
            "--domain",
            "DOCU",
            "--scope",
            rel_file,
            "--declared-dirty",
            rel_file,
            "--risk",
            "示例风险",
            "--non-goal",
            "不改其他文件",
            "--allowed-provider",
            "gemini",
            "--original-request",
            objective,
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复原文件",
        ],
    )
    assert plan_res.exit_code == 0, plan_res.output
    plan_hash = json.loads(plan_res.output)["plan_hash"]
    return PmFacadeService(repo).approve_pending_planning_scope_card(
        request_id,
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )


def test_pm_today_unopened_workspace_stays_read_only_and_guides_studio_open(isolated_account: Path) -> None:
    runner = CliRunner()
    repo = isolated_account / "unopened-repo"
    _init_personal_git_repo(repo, pin="TestPinToday01")

    res = runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["schema_version"] == "pm-today.v1"
    assert data["needs_studio_open"] is True
    assert data["workspace_error"] == ""
    assert "studio open" in data["next_command"]
    assert personal_state_root(repo) is None

    text_res = runner.invoke(cli, ["-w", str(repo), "pm", "today"])
    assert text_res.exit_code == 0, text_res.output
    assert "studio open" in text_res.output
    assert personal_state_root(repo) is None


def test_pm_today_distinguishes_damaged_registry_and_preserves_control_root(isolated_account: Path) -> None:
    runner = CliRunner()

    # 1. Corrupted team registry MUST be reported as workspace_error, never needs_studio_open.
    damaged = isolated_account / "damaged-studio"
    _init_personal_git_repo(damaged, pin="TestPinTodayDamaged")
    reg = damaged / REGISTRY
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text("{broken-json", encoding="utf-8")
    damaged_data = json.loads(runner.invoke(cli, ["-w", str(damaged), "pm", "today", "--json"]).output)
    assert damaged_data["needs_studio_open"] is False
    assert damaged_data["workspace_error"]
    assert damaged_data["next_command"] == ""
    damaged_text = runner.invoke(cli, ["-w", str(damaged), "pm", "today"]).output
    assert "工作区登记异常" in damaged_text
    assert "studio open" not in damaged_text

    # 2. Deleted committed team registry MUST also be reported as workspace_error, never needs_studio_open.
    reg.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": "SW-2099-905", "project_root": ".", "development_root": "."}],
            }
        ),
        encoding="utf-8",
    )
    _git(damaged, "add", REGISTRY.as_posix())
    _git(
        damaged,
        "-c",
        "user.name=Synthetic",
        "-c",
        "user.email=synthetic@example.invalid",
        "commit",
        "-qm",
        "commit team registry",
    )
    reg.unlink()
    deleted_data = json.loads(runner.invoke(cli, ["-w", str(damaged), "pm", "today", "--json"]).output)
    assert deleted_data["needs_studio_open"] is False
    assert "登记" in deleted_data["workspace_error"]
    assert deleted_data["next_command"] == ""

    # 3. Split --control-root MUST be preserved in generated CLI commands.
    control = isolated_account / "split-control"
    _init_registered_studio(control, pid="SW-2099-906", pin="TestPinSplit")
    work_dir = isolated_account / "split-exec"
    _git(control, "worktree", "add", "--quiet", "--detach", str(work_dir))
    ContinuityStore(control).initialize("2026-12-07T00:00:00Z", "synthetic")
    PmIntakeService(control).note(
        request_id="NOTE-SPLIT-001",
        project_id="SW-2099-906",
        title="独立控制根测试",
        original_words="确认控制根保留",
        kind_hint=IntakeKind.ITERATION,
        recorded_by="no-agent-marker",
    )
    split_report = BossTodayService(work_dir, control_root=control).report()
    assert split_report["top_action"] is not None
    assert f'--control-root "{control.resolve()}"' in split_report["top_action"]["command"]


def test_pm_today_priority_ladder_and_reject_triage_never_recommends_confirm(isolated_account: Path) -> None:
    runner = CliRunner()
    pin = "TestPinToday02"
    repo = isolated_account / "boss-demo"
    _init_personal_git_repo(repo, pin=pin)

    opened = runner.invoke(cli, ["-w", str(repo), "studio", "open"])
    assert opened.exit_code == 0, opened.output
    pid = json.loads(opened.output)["project_id"]

    empty = runner.invoke(cli, ["-w", str(repo), "pm", "today"])
    assert empty.exit_code == 0, empty.output
    assert "现在没有要你出手的事" in empty.output

    # A REJECT triage item MUST NOT recommend `pm inbox confirm` and MUST be non-actionable.
    ContinuityStore(repo).initialize("2026-12-07T00:00:00Z", "synthetic")
    intake = PmIntakeService(repo)
    reject_item, _ = intake.propose(
        request_id="REQ-REJECT-001",
        project_id=pid,
        title="超出边界的提案",
        classification=IntakeClassification(kind=IntakeKind.ITERATION, domain="DOCU"),
        ticket=TriageTicket(
            original_words="建议退回的事项",
            affects=pid,
            duplicate_check="无重复",
            evidence=("file:notes.txt",),
            disposition=Disposition.REJECT,
            rationale="不在当前范围，建议退回",
            alternatives=("直接关闭",),
            cost_risk="低",
        ),
        proposed_by="no-agent-marker",
    )
    today_rej = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today_rej["top_action"]["item_id"] == reject_item.item_id
    assert today_rej["top_action"]["actionable"] is False
    assert "pm inbox confirm" not in today_rej["top_action"]["command"]
    assert f"pm inbox show {reject_item.item_id}" in today_rej["top_action"]["command"]

    # Adding an actionable raw note outranks the non-actionable REJECT triage item.
    note_res = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "pm",
            "inbox",
            "note",
            "--project-id",
            pid,
            "--title",
            "增加输出汇总",
            "--original-words",
            "把运行结果汇总成一句话",
        ],
    )
    assert note_res.exit_code == 0, note_res.output
    note_id = json.loads(note_res.output)["note"]["note_id"]

    today1 = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today1["top_action"]["kind"] == "raw_note"
    assert today1["top_action"]["actionable"] is True

    # Confirmable triage proposal outranks raw note & REJECT item.
    proposed = DailyTriageService(repo).propose(pid, note_id, domain="DOCU", acceptance=("输出清晰",))
    today2 = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today2["top_action"]["kind"] == "confirm_triage"
    assert today2["top_action"]["actionable"] is True
    assert proposed["item_id"] in today2["top_action"]["command"]
    assert "pm inbox confirm" in today2["top_action"]["command"]


def test_pm_today_and_board_surface_all_pending_acceptances_while_another_mission_is_active(
    isolated_account: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directed P1 #1 verification: active A must never mask pending-acceptance B or collapse B & C."""
    runner = CliRunner()
    pin = "TestPinAcceptMulti"
    pid = "SW-2099-907"
    repo = isolated_account / "multi-accept-demo"
    _init_registered_studio(repo, pid=pid, pin=pin)

    ContinuityStore(repo).initialize("2026-12-07T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("gemini")
    cred_file = isolated_account / "gemini.key"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=pin, destination=cred_file)

    switcher = MissionSwitchService(repo)

    def deliver_to_acceptance(
        req_id: str, rel_file: str, title: str, new_text: str
    ) -> tuple[PlanningApprovalResult, Path]:
        approved = _plan_and_approve_doc_order(runner, repo, pid, pin, req_id, f"{pid}/{rel_file}", title)
        switcher.switch(
            project_id=pid,
            to_mission_id=approved.mission_id,
            reason=f"执行 {req_id}",
            summary="切换焦点",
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
            station = Path(json.loads(claimed.output)["workstation"])
            (station / pid / rel_file).write_bytes(new_text.encode("utf-8"))
            submitted = runner.invoke(
                cli, ["-w", str(repo), "agent", "desk", "submit", "--project-id", pid, "--request-id", req_id]
            )
            assert submitted.exit_code == 0, submitted.output
            return approved, station
        finally:
            monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
            monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # Deliver B, let its 30m execution lease expire naturally while waiting for boss acceptance,
    # deliver C to ACCEPTANCE_PENDING, then make A ACTIVE in the exact same project!
    clock_offset = [timedelta(0)]
    monkeypatch.setattr(
        ContinuityStore,
        "_utc_now",
        lambda _self: datetime.now(UTC) + clock_offset[0],
    )
    monkeypatch.setattr(
        ExecutionDispatchService,
        "_utc_now",
        lambda _self: datetime.now(UTC) + clock_offset[0],
    )
    mission_b, station_b = deliver_to_acceptance("REQ-ACC-B", "b.txt", "待验收工单 B", "b1\n")
    clock_offset[0] = timedelta(minutes=35)
    mission_c, _station_c = deliver_to_acceptance("REQ-ACC-C", "c.txt", "待验收工单 C", "c1\n")
    clock_offset[0] = timedelta(minutes=36)
    mission_a = _plan_and_approve_doc_order(runner, repo, pid, pin, "REQ-ACT-A", f"{pid}/a.txt", "在办工单 A")
    switcher.switch(
        project_id=pid,
        to_mission_id=mission_a.mission_id,
        reason="开办 A",
        summary="B 与 C 均已交品控等待验收",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    # Verify snapshot board (GUI source of truth) AND CLI `pm today` both show B and C unmasked!
    snapshot = PmCockpitService(repo).snapshot()
    assert snapshot.projects[0].mission_id == mission_a.mission_id
    board_accepts = [card for card in snapshot.boards[0].waiting if card.acceptance_pending]
    assert {card.mission_id for card in board_accepts} == {mission_b.mission_id, mission_c.mission_id}
    assert all(card.can_accept and card.acceptance_pin_required for card in board_accepts)

    report = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert report["counts"]["accept"] == 2
    assert report["counts"]["active"] == 1
    assert report["active"][0]["mission_id"] == mission_a.mission_id
    accept_rows = [row for row in report["attention"] if row["kind"] == "accept"]
    assert {row["mission_id"] for row in accept_rows} == {mission_b.mission_id, mission_c.mission_id}
    assert all(row["actionable"] and f"pm accept --mission-id {row['mission_id']}" in row["command"] for row in accept_rows)

    # Original acceptance gate must remain enforced: tampering B's verified worktree marks B non-actionable,
    # while C remains actionable and becomes top_action!
    (station_b / pid / "b.txt").write_bytes(b"b1-tampered\n")
    tampered_snapshot = PmCockpitService(repo).snapshot()
    by_id = {card.mission_id: card for card in tampered_snapshot.boards[0].waiting if card.acceptance_pending}
    assert by_id[mission_b.mission_id].can_accept is False
    assert by_id[mission_c.mission_id].can_accept is True

    tampered_report = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert tampered_report["top_action"]["mission_id"] == mission_c.mission_id
    assert tampered_report["top_action"]["actionable"] is True
    row_b = next(row for row in tampered_report["attention"] if row["mission_id"] == mission_b.mission_id)
    assert row_b["actionable"] is False
    assert "pm accept" not in row_b["command"]


def test_stale_focus_suggestion_cannot_park_later_focused_mission(isolated_account: Path) -> None:
    """Directed P1 #2 verification: CLI gives read-only guidance and stale GUI focus choice leaves C ACTIVE."""
    runner = CliRunner()
    pin = "TestPinFocusGuard"
    repo = isolated_account / "focus-drift-demo"
    _init_personal_git_repo(repo, pin=pin)

    pid = json.loads(runner.invoke(cli, ["-w", str(repo), "studio", "open"]).output)["project_id"]
    ContinuityStore(repo).initialize("2026-12-07T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("gemini")
    switcher = MissionSwitchService(repo)

    mission_a = _plan_and_approve_doc_order(runner, repo, pid, pin, "REQ-FOC-A", "a.txt", "任务 A")
    mission_b = _plan_and_approve_doc_order(runner, repo, pid, pin, "REQ-FOC-B", "b.txt", "任务 B")
    mission_c = _plan_and_approve_doc_order(runner, repo, pid, pin, "REQ-FOC-C", "c.txt", "任务 C")

    switcher.switch(
        project_id=pid,
        to_mission_id=mission_a.mission_id,
        reason="先办 A",
        summary="首次聚焦",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    # Snapshot & CLI captured while A is active.
    cockpit = PmCockpitService(repo)
    snap_at_a = cockpit.snapshot()
    prior_a = snap_at_a.boards[0].active[0]
    target_b = next(card for card in snap_at_a.boards[0].waiting if card.mission_id == mission_b.mission_id)

    today_at_a = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    focus_b = next(row for row in today_at_a["attention"] if row.get("mission_id") == mission_b.mission_id)
    assert "pm switch" not in focus_b["command"]
    assert "切换前状态已核对" not in focus_b["command"]
    assert f"pm missions --pid {pid}" in focus_b["command"]

    # Meanwhile, owner switches focus from A to C!
    switcher.switch(
        project_id=pid,
        to_mission_id=mission_c.mission_id,
        reason="改办 C",
        summary="A 已暂停在步骤 1",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    # Replaying the stale GUI focus choice captured when A was active MUST be refused, leaving C ACTIVE!
    with pytest.raises(PmCockpitError):
        cockpit.focus_manual_ticket(
            pid,
            target_b.mission_id,
            target_b.version,
            prior_a.mission_id,
            prior_a.version,
            "旧快照断点",
            pin,
        )
    store = ContinuityStore(repo)
    assert store.get_mission(mission_c.mission_id).state.value == "ACTIVE"
    assert store.get_mission(mission_b.mission_id).state.value == "AWAITING_APPROVAL"


def test_boss_attention_strip_qml_aligns_with_cli_and_avoids_objectname_collisions() -> None:
    qml_root = Path(auto_pm.__file__).resolve().parent / "ui" / "qml"
    strip = qml_root / "components" / "BossAttentionStrip.qml"
    view = qml_root / "views" / "BossCockpitView.qml"
    assert strip.is_file() and view.is_file()
    strip_text = strip.read_text(encoding="utf-8")
    view_text = view.read_text(encoding="utf-8")
    assert 'objectName: "bossAttentionStrip"' in strip_text
    assert 'objectName: "bossAttentionPrimaryButton"' in strip_text
    assert "mission.acceptance_pending === true" in strip_text
    assert "待整理原话" in strip_text
    assert "Components.BossAttentionStrip" in view_text
    for existing in ("confirmDailyItem", "approveScopeButton", "acceptMissionButton", "focusManualTicketButton"):
        assert f'objectName: "{existing}"' not in strip_text
