"""Regression tests for WBS-07 cross-session resume handoff clarity, scope exposure, and fail-closed bounds."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.application.core.agent_desk import AgentDeskService
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli
from auto_pm.ui.cli.onboard_report import render_report
from auto_pm.ui.cli.onboard_summary import render_onboard_text


@pytest.fixture
def isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setattr(Path, "home", lambda: profile)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (
        *AGENT_MARKERS,
        "AUTO_PM_AGENT",
        "AUTO_PM_DESK_CREDENTIAL",
        "AUTO_PM_DESK_CREDENTIAL_FILE",
        "GEMINI_CLI",
        "GEMINI_CLI_SESSION_ID",
    ):
        monkeypatch.delenv(marker, raising=False)
    for key in list(os.environ):
        if key.startswith("CODEX_"):
            monkeypatch.delenv(key, raising=False)
    return tmp_path


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Fixture",
        GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture",
        GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    return proc.stdout.strip()


def _setup_active_resumable_project(base: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str, str, str]:
    vault = base / "spec-vault"
    vault.mkdir(exist_ok=True)
    (vault / "py_spec.md").write_text("# Synthetic Python Spec\n", encoding="utf-8")
    (vault / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    "SYN-PY-001": {
                        "domain": "python",
                        "lifecycle": "stable",
                        "version": "1.0.0",
                        "canonical_path": "py_spec.md",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bind_spec_vault(vault)

    repo = base / "group_a" / "demo-app"
    (repo / "docs").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo-app"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / ".copier-answers.yml").write_text(
        json.dumps({"project_name": "demo-app", "stack": "python", "business_line": "SW"}),
        encoding="utf-8",
    )
    (repo / "docs" / "regression_checklist.md").write_text(
        "# Checklist\n- Step 1: todo\n- Step 2: todo\n", encoding="utf-8"
    )
    pin = secrets.token_urlsafe(20)
    _git(repo, "init", "-q", "-b", "main")
    ApprovalProofService(repo).write_working_keys([make_key("Owner-Trial", pin, n=1024)])
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init demo-app")

    slot = register_personal_workspace(repo)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    store = ContinuityStore(repo)
    store.initialize("2026-12-19T00:00:00Z", "fixture")
    AgentRegistryService(repo).register("gemini")
    cred_file = base / "gemini.cred"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=pin, destination=cred_file)

    request_id = "REQ-WBS07-UNIT-001"
    runner = CliRunner()
    plan_res = runner.invoke(
        cli,
        [
            "-w", str(repo),
            "pm", "plan",
            "--project-id", pid,
            "--request-id", request_id,
            "--objective", "补齐两例回归检查记录（步骤1与步骤2）",
            "--original-request", "补齐两例回归检查记录",
            "--acceptance", "步骤1：输入错误提示已记录",
            "--acceptance", "步骤2：行序校验已记录",
            "--kind", "iteration",
            "--scope", "docs/regression_checklist.md",
            "--declared-dirty", "docs/regression_checklist.md",
            "--risk", "仅修改文档",
            "--non-goal", "不改其他文件",
            "--allowed-provider", "gemini",
            "--safety-circuit", "否",
            "--check", "git -C {worktree} diff --check => 0",
            "--check", "git -C {worktree} status --short => 0",
            "--rollback", "还原 docs/regression_checklist.md",
        ],
        catch_exceptions=False,
    )
    assert plan_res.exit_code == 0, plan_res.output
    plan = json.loads(plan_res.output)

    approved = PmFacadeService(repo).approve_pending_planning_scope_card(
        request_id,
        expected_plan_hash=plan["plan_hash"],
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="启动两步任务",
        summary="启动步骤1",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    claimed = AgentDeskService(repo).act("claim", project_id=pid, request_id=request_id)
    run_id = claimed["run_id"]
    station = Path(claimed["workstation"])
    (station / "docs" / "regression_checklist.md").write_text(
        "# Checklist\n- Step 1: STEP1-DONE\n- Step 2: todo\n", encoding="utf-8"
    )
    cp_res = runner.invoke(
        cli,
        [
            "-w", str(repo),
            "continuity", "checkpoint", "create",
            "--checkpoint-id", "CP-UNIT-STEP1",
            "--run-id", run_id,
            "--owner", "manual:gemini",
            "--lease-wallet",
            "--summary", "步骤1已完成（STEP1-DONE），待续做步骤2",
            "--evidence", "docs/regression_checklist.md#step1",
            "--idempotency-key", "unit-wbs07-cp1",
        ],
        catch_exceptions=False,
    )
    assert cp_res.exit_code == 0, cp_res.output
    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
    monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)
    return repo, pid, approved.mission_id, run_id, str(station)


def test_wbs07_onboard_and_clarify_expose_approved_resume_scope_without_bypassing_new_requests(
    isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pid, mission_id, run_id, station = _setup_active_resumable_project(isolated_profile, monkeypatch)
    service = AgentOnboardService(repo)

    # 1. Handoff clipboard preserves exact two-line JSON argv contract while exempting verified RESUME_WORKSTATION.
    handoff = service.build_handoff(
        pid, cli_argv=["python", "-I", "-B", "-X", "utf8", "-m", "auto_pm", "-w", str(repo)]
    )
    clip = handoff["clipboard_text"]
    bracket_lines = [json.loads(line) for line in clip.splitlines() if line.startswith("[")]
    assert bracket_lines == [handoff["clarify_command_template"], handoff["command"]]
    assert json.loads(clip.splitlines()[-1]) == handoff["command"]
    assert "RESUME_WORKSTATION" in clip
    assert "无需对该原单重跑新需求澄清闸门" in clip

    # 2. Onboard JSON exposes approved scope_paths, declared_dirty_paths, acceptance_criteria consistently.
    raw = service.onboard(project_id=pid, expect_identity=handoff["binding_identity"], personal_handoff=True)
    ptr = raw["resume_pointers"]["missions"][0]
    order = raw["orders"]["active_missions"][0]
    assert ptr["mission_id"] == order["mission_id"] == mission_id
    assert ptr["run_id"] == order["run_id"] == run_id
    assert ptr["checkpoint_id"] == "CP-UNIT-STEP1"
    assert ptr["scope_paths"] == order["scope_paths"] == ["docs/regression_checklist.md"]
    assert ptr["declared_dirty_paths"] == order["declared_dirty_paths"] == ["docs/regression_checklist.md"]
    assert ptr["acceptance_criteria"] == order["acceptance_criteria"] == [
        "步骤1：输入错误提示已记录",
        "步骤2：行序校验已记录",
    ]

    # 3. Onboard report & summary render approved scope, acceptance criteria, resume guide, and credential boundary.
    md = render_report(raw)
    assert "原批准范围 `docs/regression_checklist.md`" in md
    assert "原申报改动清单 `docs/regression_checklist.md`" in md
    assert "步骤1：输入错误提示已记录" in md and "步骤2：行序校验已记录" in md
    assert "续办指引：" in md and "无需对此原单重走 `agent clarify`" in md
    assert f"--run-id {run_id}" in md and "AUTO_PM_DESK_CREDENTIAL_FILE" in md
    assert "gemini.cred" not in md

    txt = render_onboard_text(raw)
    assert "原批准范围 docs/regression_checklist.md" in txt
    assert "原验收标准 步骤1：输入错误提示已记录；步骤2：行序校验已记录" in txt

    # 4. Clarify stays fail-closed for new/vague requests yet surfaces read-only active_approved_mission pointer.
    clar = service.clarify(
        project_id=pid,
        expect_identity=handoff["binding_identity"],
        personal_handoff=True,
        objective="继续完成第二步",
    )
    assert clar["read_only"] is True
    assert clar["stage"] == "clarification_required"
    assert clar["next_action"] == "ASK_CLARIFYING_QUESTIONS"
    assert clar["ready_for_scope_draft"] is False
    active = clar["active_approved_mission"]
    assert active["mission_id"] == mission_id
    assert active["run_id"] == run_id
    assert active["checkpoint_id"] == "CP-UNIT-STEP1"
    assert active["workstation_path"] == station
    assert active["scope_paths"] == ["docs/regression_checklist.md"]
    assert active["acceptance_criteria"] == ["步骤1：输入错误提示已记录", "步骤2：行序校验已记录"]
    assert "无需重走新需求澄清" in active["note"]


def test_wbs07_clarify_zero_order_does_not_create_db_and_tampered_handoff_hides_scope(
    isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Zero-order repo: clarify must NOT create continuity.db and must NOT return active_approved_mission.
    zero_repo = isolated_profile / "zero-order-demo"
    zero_repo.mkdir()
    (zero_repo / "README.md").write_text("# Zero\n", encoding="utf-8")
    _git(zero_repo, "init", "-q", "-b", "main")
    _git(zero_repo, "add", ".")
    _git(zero_repo, "commit", "-qm", "init zero")
    slot = register_personal_workspace(zero_repo)
    zpid = f"LOCAL-{slot.name[:16].upper()}"
    zservice = AgentOnboardService(zero_repo)
    zclar = zservice.clarify(project_id=zpid, objective="新增功能")
    assert "active_approved_mission" not in zclar
    assert not ContinuityStore(zero_repo).db_path.exists()

    # Tampered/unverified handoff: scope_paths, acceptance_criteria, and resume guidance must stay hidden.
    repo, pid, _mission_id, _run_id, station = _setup_active_resumable_project(isolated_profile, monkeypatch)
    # Tamper workstation git link so handoff_evidence fails closed.
    (Path(station) / ".git").unlink()

    service = AgentOnboardService(repo)
    raw = service.onboard(project_id=pid)
    ptr = raw["resume_pointers"]["missions"][0]
    assert ptr["resume_action"] == "REVIEW_HANDOFF_EVIDENCE"
    assert ptr["workstation_path"] == ""
    assert ptr["scope_paths"] == []
    assert ptr["declared_dirty_paths"] == []
    assert ptr["acceptance_criteria"] == []

    md = render_report(raw)
    assert "- 原工位 " not in md
    assert station not in md
    assert "原批准范围" not in md
    assert "原申报改动清单" not in md
    assert "原验收标准" not in md
    assert "续办指引" not in md
    assert "断点与交件边界" not in md

    clar = service.clarify(project_id=pid, objective="继续完成第二步")
    assert "active_approved_mission" not in clar
