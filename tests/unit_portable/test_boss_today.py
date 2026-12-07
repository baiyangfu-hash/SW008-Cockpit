"""Verify read-only boss daily briefing (`pm today`) and packaged top attention QML wiring."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.pm_facade_service import PmFacadeService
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
    (root / "app.py").write_text("RESULT = 0\n", encoding="utf-8")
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


def test_pm_today_unopened_workspace_stays_read_only_and_guides_studio_open(isolated_account: Path) -> None:
    runner = CliRunner()
    repo = isolated_account / "unopened-repo"
    _init_personal_git_repo(repo, pin="TestPinToday01")

    res = runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["schema_version"] == "pm-today.v1"
    assert data["needs_studio_open"] is True
    assert "studio open" in data["next_command"]
    assert personal_state_root(repo) is None

    text_res = runner.invoke(cli, ["-w", str(repo), "pm", "today"])
    assert text_res.exit_code == 0, text_res.output
    assert "studio open" in text_res.output
    assert personal_state_root(repo) is None


def test_pm_today_surfaces_priority_ladder_for_owner_decisions(isolated_account: Path) -> None:
    runner = CliRunner()
    pin = "TestPinToday02"
    repo = isolated_account / "boss-demo"
    _init_personal_git_repo(repo, pin=pin)

    # Open personal studio via CLI -> clean empty briefing
    opened = runner.invoke(cli, ["-w", str(repo), "studio", "open"])
    assert opened.exit_code == 0, opened.output
    pid = json.loads(opened.output)["project_id"]

    empty = runner.invoke(cli, ["-w", str(repo), "pm", "today"])
    assert empty.exit_code == 0, empty.output
    assert "现在没有要你出手的事" in empty.output

    # Stage 1: Raw note recorded -> surfaces as raw_note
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
    assert today1["counts"]["raw_note"] == 1
    assert today1["top_action"]["kind"] == "raw_note"

    # Stage 2: Triage proposed -> surfaces as confirm_triage ahead of raw_note
    triage = DailyTriageService(repo)
    proposed = triage.propose(pid, note_id, domain="DOCU", acceptance=("输出清晰",))
    today2 = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today2["counts"]["confirm_triage"] == 1
    assert today2["top_action"]["kind"] == "confirm_triage"
    assert proposed["item_id"] in today2["top_action"]["command"]

    # Stage 3: Register external provider & submit pending scope card -> outranks confirm_triage!
    reg_res = runner.invoke(cli, ["-w", str(repo), "agent", "register", "gemini"])
    assert reg_res.exit_code == 0, reg_res.output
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
            "REQ-TODAY-001",
            "--objective",
            "更新合成结果常量",
            "--acceptance",
            "检查无差异错误",
            "--kind",
            "iteration",
            "--domain",
            "DOCU",
            "--scope",
            "app.py",
            "--declared-dirty",
            "app.py",
            "--risk",
            "示例风险",
            "--non-goal",
            "不改其他文件",
            "--allowed-provider",
            "gemini",
            "--original-request",
            "把 RESULT 更新为 42",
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

    today3 = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today3["counts"]["approve_scope"] == 1
    assert today3["top_action"]["kind"] == "approve_scope"
    assert "REQ-TODAY-001" in today3["top_action"]["command"]

    text3 = runner.invoke(cli, ["-w", str(repo), "pm", "today"]).output
    assert "现在最该你办的一件：[待你批范围]" in text3

    # Stage 4: Scope approved -> awaits focus (focus_mission)
    approved = PmFacadeService(repo).approve_pending_planning_scope_card(
        "REQ-TODAY-001",
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    today4 = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today4["counts"]["focus_mission"] == 1
    assert any(item["kind"] == "focus_mission" and item["mission_id"] == approved.mission_id for item in today4["attention"])

    # Stage 5: Focused -> appears under active!
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="选为当前任务",
        summary="首次聚焦",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    today5 = json.loads(runner.invoke(cli, ["-w", str(repo), "pm", "today", "--json"]).output)
    assert today5["counts"]["active"] == 1
    assert today5["active"][0]["mission_id"] == approved.mission_id
    assert ContinuityStore(repo).db_path.is_file()
    assert _git(repo, "status", "--porcelain=v1", "--ignored", "--untracked-files=all").strip() == ""


def test_boss_attention_strip_qml_is_packaged_and_wired_cleanly() -> None:
    qml_root = Path(auto_pm.__file__).resolve().parent / "ui" / "qml"
    strip = qml_root / "components" / "BossAttentionStrip.qml"
    view = qml_root / "views" / "BossCockpitView.qml"
    assert strip.is_file() and view.is_file()
    strip_text = strip.read_text(encoding="utf-8")
    view_text = view.read_text(encoding="utf-8")
    assert 'objectName: "bossAttentionStrip"' in strip_text
    assert 'objectName: "bossAttentionPrimaryButton"' in strip_text
    assert "Components.BossAttentionStrip" in view_text
    # Ensure distinct objectNames so existing Qt click helpers never collide.
    for existing in ("confirmDailyItem", "approveScopeButton", "acceptMissionButton", "focusManualTicketButton"):
        assert f'objectName: "{existing}"' not in strip_text
