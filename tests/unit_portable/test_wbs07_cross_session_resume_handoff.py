"""Regression tests for WBS-07 cross-session resume handoff clarity, scope exposure, and fail-closed bounds."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from auto_pm.application.core import agent_desk
from auto_pm.application.core.agent_desk import AgentDeskService
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchError, MissionSwitchService
from auto_pm.application.core.pm_cockpit_service import PmCockpitError, PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.studio_state_service import transition
from auto_pm.contracts.continuity import DEFAULT_LEASE_SECONDS
from auto_pm.contracts.mission import MissionState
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


def _setup_active_resumable_project(
    base: Path, monkeypatch: pytest.MonkeyPatch, *, session: str = "unverified",
) -> tuple[Path, str, str, str, str]:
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
    if session == "paused":
        assert transition(repo, project_id=pid, action="pause", pin=pin)["mode"] == "PAUSED"
    if session != "unverified":
        monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
        monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    return repo, pid, approved.mission_id, run_id, str(station)


def test_wbs07_onboard_and_clarify_expose_approved_resume_scope_without_bypassing_new_requests(
    isolated_profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pid, mission_id, run_id, station = _setup_active_resumable_project(isolated_profile, monkeypatch)
    service = AgentOnboardService(repo)

    # 1. The clipboard keeps both argv arrays. A prior approval alone cannot authorize edits.
    handoff = service.build_handoff(
        pid, cli_argv=["python", "-I", "-B", "-X", "utf8", "-m", "auto_pm", "-w", str(repo)]
    )
    clip = handoff["clipboard_text"]
    bracket_lines = [json.loads(line) for line in clip.splitlines() if line.startswith("[")]
    assert bracket_lines == [handoff["clarify_command_template"], handoff["command"]]
    assert json.loads(clip.splitlines()[-1]) == handoff["command"]
    assert "RESUME_WORKSTATION" in clip
    assert "无需对该原单重跑新需求澄清闸门" in clip
    assert "仅供只读找回" in clip and "直接按 §2" not in clip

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
    assert "仅供只读找回" in md and "续办指引" not in md
    assert "continuity checkpoint create" not in md and "agent desk submit" not in md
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
    assert "仅供只读找回" in active["note"]


@pytest.mark.parametrize(
    ("session", "expected_check", "explanation"),
    [
        ("unverified", "UNVERIFIED", "当前会话凭据"),
        ("paused", "PAUSED", "工作室已暂停"),
        ("expired", "REVIEW_EXPIRED_LEASE", "原租约已到期或持有人不符"),
        ("active", "VERIFIED", "本人确认"),
    ],
)
def test_wbs07_copied_onboard_distinguishes_history_from_execution(
    isolated_profile: Path, monkeypatch: pytest.MonkeyPatch,
    session: str, expected_check: str, explanation: str,
) -> None:
    repo, pid, mission, run, station = _setup_active_resumable_project(
        isolated_profile, monkeypatch, session=session,
    )
    if session == "expired":
        # Advance only the desk's clock. Keep the original lease and its owner intact.
        class AfterLease(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Self:
                return super().now(tz) + timedelta(seconds=DEFAULT_LEASE_SECONDS + 1)

        monkeypatch.setattr(agent_desk, "datetime", AfterLease)

    handoff = AgentOnboardService(repo).build_handoff(pid, cli_argv=["auto-pm", "-w", str(repo)])
    command = json.loads(handoff["clipboard_text"].splitlines()[-1])
    assert command == handoff["command"] and command[-1] == "--json"
    runner = CliRunner()

    def read(*flags: str) -> str:
        result = runner.invoke(cli, [*command[1:-1], *flags], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert "gemini.cred" not in result.output
        return result.output

    store = ContinuityStore(repo)
    source = Path(station) / "docs/regression_checklist.md"
    before = (source.read_bytes(), store.get_lease(run).expires_at, store.latest_checkpoint(run))
    raw = json.loads(read("--json"))
    report, summary = read("--report"), read()
    assert raw["resume_check"] == expected_check
    for text in (report, summary):
        assert all(s in text for s in (mission, run, "CP-UNIT-STEP1", "STEP1-DONE", station,
                                       "原批准范围", "docs/regression_checklist.md", "原验收标准", explanation))
    if session == "active":
        assert raw["next_action"] == "RESUME_ACTIVE_MISSION"
        assert "续办指引" in report and "无需对此原单重走 `agent clarify`" in report
        assert f"--run-id {run}" in report and "agent desk submit" in report
        # Missing verification on an older report, or a blocker, must suppress all action templates.
        missing = dict(raw)
        missing.pop("resume_check")
        assert "仅供只读找回" in render_report(missing)
        assert "续办指引" not in render_report(missing)
        approval = next(c for c in raw["checks"] if c["id"] == "approval_proof")
        approval.update(status="blocked", summary="合成审批状态待核")
        raw["project"]["approval_readiness"] = "BLOCKED"
        report, summary = render_report(raw), render_onboard_text(raw)
        assert "先核对本节阻断项" in report and "先核对上方阻断项" in summary
    else:
        assert raw["next_action"] == "REVIEW_RESUME_CONDITIONS"
    for text in (report, summary):
        assert "仅供只读找回" in text
        assert not any(s in text for s in ("续办指引", "continuity checkpoint create", "agent desk submit"))
    assert (source.read_bytes(), store.get_lease(run).expires_at, store.latest_checkpoint(run)) == before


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


@pytest.mark.parametrize("stage", ["approval", "readback", "selection", "selection_io", "success", "occupied"])
def test_scope_focus_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    """Use the QML slot and its actual completion signal, with no live authorization or work."""
    from PySide6.QtCore import QCoreApplication, QThreadPool

    from auto_pm.ui.qml.bridges.pm_cockpit_bridge import PmCockpitBridge

    app = QCoreApplication.instance() or QCoreApplication([])
    now = datetime.now().astimezone()
    store = Mock(spec=ContinuityStore)
    store.get_mission.return_value = SimpleNamespace(
        state=MissionState.AWAITING_APPROVAL, mission_id="M1", subject_project_id="PROJECT",
        version=3, authority=SimpleNamespace(
            routing=SimpleNamespace(allowed_providers=("synthetic",)),
            valid_from=now - timedelta(hours=1), expires_at=now + timedelta(hours=1),
        ),
    )
    store.list_missions_by_board.return_value = SimpleNamespace(active=("other",) if stage == "occupied" else ())
    service = PmCockpitService(tmp_path, store=store, now=lambda: now)
    approval = Mock(return_value=SimpleNamespace(mission_id="M1"))
    selection = Mock()
    monkeypatch.setattr(service, "approve_scope", approval)
    monkeypatch.setattr(MissionSwitchService, "switch", selection)
    if stage == "approval":
        approval.side_effect = PmCockpitError("范围未能批准")
    elif stage == "readback":
        store.get_mission.side_effect = OSError("synthetic read failure")
    elif stage == "selection":
        selection.side_effect = MissionSwitchError("synthetic switch failure")
    elif stage == "selection_io":
        selection.side_effect = OSError("synthetic write acknowledgement unavailable")

    pool = QThreadPool()
    bridge = PmCockpitBridge(str(tmp_path), service=service, facade=Mock(spec=PmFacadeService), thread_pool=pool)
    events: list[tuple[str, bool, str]] = []
    bridge.scopeApprovalFinished.connect(lambda req, ok, note: events.append((req, ok, note)))
    assert bridge.approveScope("R1", "plan", "unit-test", True)["accepted"]
    worker = bridge._approve_workers["R1"]
    assert pool.waitForDone(5000)
    bridge._poll_approve_workers()
    assert app is not None and worker.done and not worker._approval_pin
    approval.assert_called_once()
    assert selection.call_count == int(stage in {"selection", "selection_io", "success"})
    if selection.called:
        assert selection.call_args.kwargs["expected_active"] == ("", 0)
        assert selection.call_args.kwargs["expected_target_version"] == 3
    (req, ok, message), = events
    assert req == "R1" and ok is (stage != "approval")
    if stage == "approval":
        store.get_mission.assert_not_called()
        assert "范围未能批准" in message and "范围已批准" not in message
    elif stage == "success":
        assert "范围已批准并设为当前办理任务" in message
    elif stage == "occupied":
        assert "范围已批准" in message and "并设为当前" not in message
    else:
        assert "范围已批准" in message and "选定状态请刷新核对" in message
        assert not any(word in message for word in ("并设为当前", "未自动设为", "等待领取", "synthetic"))


_QT_APPROVE_AND_FOCUS_CHILD = r"""
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from click.testing import CliRunner
from PySide6.QtCore import QObject, QPoint, Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtTest import QTest

from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.github_integration import save_github_enabled
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui import boss_qml_window
from auto_pm.ui.cli.__main__ import cli

base = Path(sys.argv[1])
for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
    os.environ.pop(marker, None)
for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
    os.environ[key] = str(base / "profile")

vault = base / "spec-vault"
vault.mkdir()
(vault / "py_spec.md").write_text("# Synthetic Spec\n", encoding="utf-8")
(vault / "spec_registry.json").write_text(
    json.dumps({"specs": {"SYN-PY-001": {"domain": "python", "lifecycle": "stable", "version": "1.0.0", "canonical_path": "py_spec.md"}}}),
    encoding="utf-8",
)
bind_spec_vault(vault)

repo = base / "single-pin-demo"
(repo / "docs").mkdir(parents=True)
(repo / "pyproject.toml").write_text('[project]\nname = "single-pin"\nversion = "0.1.0"\n', encoding="utf-8")
(repo / ".copier-answers.yml").write_text(json.dumps({"project_name": "single-pin", "stack": "python", "business_line": "SW"}), encoding="utf-8")
(repo / "docs" / "a.md").write_text("# A\n", encoding="utf-8")
(repo / "docs" / "b.md").write_text("# B\n", encoding="utf-8")
(repo / "docs" / "c.md").write_text("# C\n", encoding="utf-8")

def git(*args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)

pin = secrets.token_urlsafe(24)
git("init", "-q", "-b", "main")
ApprovalProofService(repo).write_working_keys([make_key("Owner-Trial", pin, n=1024)])
git("add", ".")
git("commit", "-qm", "init single-pin demo")
slot = register_personal_workspace(repo)
pid = f"LOCAL-{slot.name[:16].upper()}"
save_github_enabled(repo, False)

store = ContinuityStore(repo)
store.initialize("2026-12-19T00:00:00Z", "fixture")
AgentRegistryService(repo).register("gemini")
runner = CliRunner()

def create_plan(req_id: str, doc_rel: str, title: str) -> None:
    res = runner.invoke(
        cli,
        [
            "-w", str(repo), "pm", "plan", "--project-id", pid, "--request-id", req_id,
            "--objective", title, "--original-request", title, "--acceptance", f"{doc_rel} 已更新",
            "--kind", "iteration", "--scope", doc_rel, "--declared-dirty", doc_rel,
            "--risk", "仅文档改动", "--non-goal", "不改其他文件", "--allowed-provider", "gemini",
            "--safety-circuit", "否", "--check", "git -C {worktree} diff --check => 0",
            "--rollback", f"还原 {doc_rel}",
        ],
        catch_exceptions=False,
    )
    assert res.exit_code == 0, res.output

# Card 1 on empty board -> user explicitly unchecks auto-focus -> stays AWAITING_APPROVAL
create_plan("REQ-SP-001", "docs/a.md", "空看板取消勾选仅批准")
# Card 2 on empty board -> default checked -> single PIN approves AND focuses -> ACTIVE
create_plan("REQ-SP-002", "docs/b.md", "空看板一次口令批准并选定")

app = QGuiApplication([])
QQuickStyle.setStyle("Basic")
engine = QQmlApplicationEngine()
bridge = boss_qml_window.build_cockpit_bridge(str(repo))
engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
qml = Path(boss_qml_window.__file__).parent / "qml" / "boss_main.qml"
engine.load(QUrl.fromLocalFile(str(qml)))
window, = engine.rootObjects()
bridge.open_studio_window()

def find_all(name: str):
    hits = []
    def visit(item):
        if item.objectName() == name and item.isVisible() and item.width() > 0:
            hits.append(item)
        for ch in item.childItems():
            visit(ch)
    visit(window.contentItem())
    return hits

def find(name: str):
    hits = find_all(name)
    return hits[0] if hits else None

def wait(probe, timeout_s: float = 30.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        v = probe()
        if v:
            return v
        QTest.qWait(40)
        time.sleep(0.02)
    w_info = {k: (w.done, w.result) for k, w in bridge._approve_workers.items()}
    raise AssertionError(
        f"Timed out waiting for {probe}; status={window.property('statusMessage')!r} "
        f"alert={window.property('actionAlert')!r} approve_workers={w_info!r} "
        f"missions={[(m.title, m.state.value) for m in store.list_missions(pid)]!r}"
    )

def click_ctrl(ctrl) -> None:
    pt = ctrl.mapToScene(ctrl.boundingRect().center())
    if pt.y() > window.height() - 16 or pt.y() < 40:
        anc = ctrl.parentItem()
        while anc and anc.metaObject().indexOfProperty("contentY") < 0:
            anc = anc.parentItem()
        if anc:
            anc.setProperty("contentY", max(0, anc.property("contentY") + pt.y() - window.height() / 2))
            QTest.qWait(40)
            pt = ctrl.mapToScene(ctrl.boundingRect().center())
    QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(round(pt.x()), round(pt.y())))
    QTest.qWait(50)

def click(name: str, index: int = 0) -> None:
    QTest.qWait(120)
    ctrl = wait(lambda: btns[index] if len(btns := find_all(name)) > index and btns[index].isEnabled() else None)
    click_ctrl(ctrl)

results = {}
try:
    wait(lambda: window.property("currentProjectId") == pid)
    wait(lambda: len(find_all("approveScopeButton")) >= 2)

    # Case A: Empty board, uncheck auto-focus checkbox -> approves ONLY (AWAITING_APPROVAL)
    click("approveScopeButton", 0)
    cb1 = wait(lambda: find("approveAndFocusCheckBox"))
    results["caseA_cb_visible"] = bool(cb1.isVisible())
    results["caseA_cb_default_checked"] = bool(cb1.property("checked"))
    cb1.setProperty("checked", False)
    wait(lambda: find("humanProofInput")).setProperty("text", pin)
    click("humanProofSubmit")
    wait(lambda: not find("humanProofInput"))
    wait(lambda: not bridge._approve_workers and len(store.list_missions(pid)) == 1)
    m1 = store.list_missions(pid)[0]
    results["caseA_state"] = m1.state.value
    results["caseA_runs"] = len(store.list_runs(m1.root_work_id, include_terminal=True))

    # Wait for snapshot refresh so pending cards list updates
    wait(lambda: len(find_all("approveScopeButton")) == 1)
    QTest.qWait(150)

    # Case B: Still empty active board, keep default checked -> single PIN approves AND focuses to ACTIVE!
    click("approveScopeButton", 0)
    cb2 = wait(lambda: find("approveAndFocusCheckBox"))
    results["caseB_cb_visible"] = bool(cb2.isVisible())
    results["caseB_cb_default_checked"] = bool(cb2.property("checked"))
    wait(lambda: find("humanProofInput")).setProperty("text", pin)
    click("humanProofSubmit")
    wait(lambda: not find("humanProofInput"))
    wait(lambda: not bridge._approve_workers and "范围已批准并设为当前办理任务" in str(window.property("statusMessage")))
    wait(lambda: len(store.list_missions(pid)) == 2)
    wait(lambda: any(m.state.value == "ACTIVE" for m in store.list_missions(pid)))
    missions_b = {m.title: m for m in store.list_missions(pid)}
    m2 = missions_b["空看板一次口令批准并选定"]
    results["caseB_state"] = m2.state.value
    results["caseB_runs"] = len(store.list_runs(m2.root_work_id, include_terminal=True))
    results["caseB_status_msg"] = str(window.property("statusMessage"))

    # Case C: Non-empty active board -> add Card 3 -> checkbox MUST be hidden, active mission untouched!
    wait(lambda: not bridge.pending_tasks())
    create_plan("REQ-SP-003", "docs/c.md", "非空看板不抢占现有在办")
    wait(lambda: bridge.requestSnapshot()["accepted"])
    wait(lambda: len(find_all("approveScopeButton")) == 1)
    QTest.qWait(150)
    click("approveScopeButton", 0)
    wait(lambda: find("humanProofInput"))
    results["caseC_cb_hidden_when_active_exists"] = find("approveAndFocusCheckBox") is None
    find("humanProofInput").setProperty("text", pin)
    click("humanProofSubmit")
    wait(lambda: not find("humanProofInput"))
    wait(lambda: not bridge._approve_workers and len(store.list_missions(pid)) == 3)
    missions_c = {m.title: m for m in store.list_missions(pid)}
    results["caseC_m3_state"] = missions_c["非空看板不抢占现有在办"].state.value
    results["caseC_m2_still_active"] = missions_c["空看板一次口令批准并选定"].state.value == "ACTIVE"
    results["caseC_total_runs"] = sum(
        len(store.list_runs(m.root_work_id, include_terminal=True)) for m in store.list_missions(pid)
    )
    print("SINGLE_PIN_RESULT:" + json.dumps(results, ensure_ascii=False))
finally:
    window.close()
    assert boss_qml_window.shutdown_cockpit(engine, bridge)
"""


def test_empty_board_single_pin_approve_and_focus_in_cockpit_gui(tmp_path: Path) -> None:
    import sys

    import auto_pm

    repo_root = Path(auto_pm.__file__).resolve().parent.parent
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_", "GEMINI_"))
    }
    env.update(
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
        QML_DISABLE_DISK_CACHE="1",
        PYTHONIOENCODING="utf-8",
        PYTHONPATH=str(repo_root),
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _QT_APPROVE_AND_FOCUS_CHILD, str(tmp_path)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"Single-PIN Qt test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("SINGLE_PIN_RESULT:"):
            payload = json.loads(line[len("SINGLE_PIN_RESULT:") :])
            break
    assert payload is not None, f"Missing SINGLE_PIN_RESULT:\n{proc.stdout}"

    assert payload["caseA_cb_visible"] is True
    assert payload["caseA_cb_default_checked"] is True
    assert payload["caseA_state"] == "AWAITING_APPROVAL"
    assert payload["caseA_runs"] == 0

    assert payload["caseB_cb_visible"] is True
    assert payload["caseB_cb_default_checked"] is True
    assert payload["caseB_state"] == "ACTIVE"
    assert payload["caseB_runs"] == 0
    assert "范围已批准并设为当前办理任务" in payload["caseB_status_msg"]

    assert payload["caseC_cb_hidden_when_active_exists"] is True
    assert payload["caseC_m3_state"] == "AWAITING_APPROVAL"
    assert payload["caseC_m2_still_active"] is True
    assert payload["caseC_total_runs"] == 0

