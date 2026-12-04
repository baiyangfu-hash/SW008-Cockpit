"""Owner selects one approved manual ticket while another card has a live synthetic Run."""

import json
import os
import secrets
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

import auto_pm
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import (
    REGISTRY_RELATIVE_PATH,
    ApprovalProofService,
    make_key,
)
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS, LeaseHandoverService
from auto_pm.application.core.local_execution_orchestrator import LocalExecutionOrchestrator
from auto_pm.application.core.personal_project import personal_project_mapping
from auto_pm.application.core.pm_cockpit_service import PmCockpitError, PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.contracts.intake import IntakeClassification
from auto_pm.contracts.plan_checklist import PlanChecklist, parse_acceptance_check
from auto_pm.contracts.pm_facade import PlanningExecutionGrant, PmIntent
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.local_executor import LocalCodexExecutor
from auto_pm.infrastructure.personal_workspace import register_personal_workspace


@pytest.fixture
def two_cards(tmp_path, monkeypatch):
    profile = tmp_path / "Synthetic profile"
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for key in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "Synthetic project"
    root.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, timeout=30)
    git("init", "-q", "-b", "main")
    (root / ".copier-answers.yml").write_text("project_id: SW-2099-654\nproject_name: Drawing\nbusiness_line: SW\nstack: python\n")
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    (specs / "synthetic.md").write_text("Synthetic practice", encoding="utf-8")
    (specs / "spec_registry.json").write_text(json.dumps({"specs": {domain: {
        "domain": domain, "version": "1.0", "lifecycle": "stable", "canonical_path": specs.name + "/synthetic.md",
    } for domain in ("python", "plc")}}), encoding="utf-8")
    pin, second_pin = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    owner = make_key("Synthetic owner", pin, n=2**10)
    ApprovalProofService(root).write_working_keys([owner, make_key("Second reviewer", second_pin, n=2**10)])
    registry = root / REGISTRY_RELATIVE_PATH
    policy = json.loads(registry.read_text(encoding="utf-8"))
    policy["studio_owner_key_id"] = owner.key_id
    registry.write_text(json.dumps(policy), encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid", "commit", "-qm", "synthetic policies")
    register_personal_workspace(root)
    pid = personal_project_mapping(root).project_id
    store = ContinuityStore(root)
    store.initialize("2099-01-01T00:00:00+00:00", "synthetic")
    AgentRegistryService(root).register("gemini")
    facade = PmFacadeService(root)
    def approve(name, providers):
        intent = PmIntent(request_id="REQ-FOCUS-" + name, subject_project_id=pid,
                          objective="Synthetic " + name, acceptance_criteria=("check synthetic drawing",))
        files = (name + ".txt",)
        grant = PlanningExecutionGrant(
            adapter="manual" if providers else "codex", approved_model="manual" if providers else "synthetic",
            allowed_providers=providers, declared_dirty_paths=files, plan_checklist=PlanChecklist(
                original_request=intent.objective, safety_circuit="否", rollback="restore drawing",
                acceptance_checks=(parse_acceptance_check("git diff --check => 0"),)),
        )
        card = facade.create_planning_scope_card(
            intent, scope_paths=files, risks=("test conflict",), non_goals=("no deployment",),
            classification=IntakeClassification(kind="BUG", domain="SCPT", impact_scope=("MODULE",)), execution_grant=grant,
        )
        approved = facade.approve_pending_planning_scope_card(intent.request_id, expected_plan_hash=card.plan_hash,
                                                              approver="", approval_evidence_ref="", approval_pin=pin)
        return card, approved
    card, a = approve("A", ())
    assert PmCockpitService(root).snapshot().projects[0].user_action == "CONFIRM_START"
    lease_token = secrets.token_urlsafe(32)
    worker = tmp_path / "synthetic_worker.py"
    worker.write_text(
        'from pathlib import Path\n'
        "print('{\"type\":\"thread.started\",\"thread_id\":\"synthetic-local-focus\"}', flush=True)\n"
        'Path("A.txt").write_text("Synthetic drawing ready", encoding="utf-8")\n',
        encoding="utf-8",
    )
    executor = LocalCodexExecutor(command_prefix=(sys.executable, "-I", str(worker)))
    launcher = PmFacadeService(root, local_orchestrator=LocalExecutionOrchestrator(root, executor=executor))
    receipt = launcher.execute_planning_foreground(
        card, expected_plan_hash=card.plan_hash, lease_token=lease_token,
        lease_token_environment="AUTO_PM_EXECUTION_LEASE_TOKEN",
    )
    assert receipt.status == "VERIFYING", receipt.status
    owner_id = store.get_lease(receipt.run_id).owner_id
    LeaseHandoverService(root).remember(receipt.run_id, owner_id, lease_token)
    _, b = approve("B", ("gemini",))
    assert store.get_mission(a.mission_id).state == "ACTIVE"
    assert store.get_mission(b.mission_id).state == "AWAITING_APPROVAL"
    assert not store.list_runs(b.work_id)
    return root, store, pid, a, b, pin, second_pin


def test_long_unicode_profile_preserves_worktree_and_ledger(tmp_path, monkeypatch):
    from auto_pm.application.core.worktree_policy_service import WorktreePolicyService
    from auto_pm.infrastructure.control_root_guard import require_governed_worktree
    from auto_pm.infrastructure.git_worktree_path import worktree_add_args
    from auto_pm.infrastructure.personal_workspace import personal_state_root

    shared = tmp_path / ("工程资料" * 8)
    root = shared / "合成工程"
    profile = shared / "个人资料"
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    root.mkdir(parents=True)

    def git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, encoding="utf-8", timeout=30,
        ).stdout.strip()

    git(root, "init", "-q", "-b", "main")
    (root / "说明.txt").write_text("synthetic\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid", "commit", "-qm", "start")
    hook_log = tmp_path / "post-checkout.log"
    monkeypatch.setenv("SW008_SYNTHETIC_HOOK_LOG", hook_log.as_posix())
    hook = root / ".git" / "hooks" / "post-checkout"
    hook.write_bytes(b'#!/bin/sh\nprintf "%s %s %s\\n" "$1" "$2" "$3" >> "$SW008_SYNTHETIC_HOOK_LOG"\n')
    hook.chmod(0o755)
    slot = register_personal_workspace(root)
    policy = WorktreePolicyService(root)
    plan = policy.select(run_id="RUN-longpath-test", allow_branch_creation=True, force_isolation=True)
    target = plan.worktree_path
    assert len((target / ".git").as_posix().encode("utf-8")) > 220
    args = worktree_add_args(root, target, ("-b", plan.branch_name), plan.git_head, error_type=RuntimeError)
    assert len((args[-2] + "/.git").encode("utf-8")) <= 220

    policy.materialize(plan)
    assert hook_log.read_text(encoding="utf-8").splitlines() == ["0" * len(plan.git_head) + " " + plan.git_head + " 1"]
    assert require_governed_worktree(root, target, expected_head=plan.git_head) == target
    assert personal_state_root(target) == slot
    assert (target / "说明.txt").read_text(encoding="utf-8") == "synthetic\n"
    assert git(target, "branch", "--show-current") == plan.branch_name
    reuse = WorktreePolicyService(target, control_root=root, reuse_isolated_root=True)
    resumed = reuse.select(run_id="RUN-longpath-test", allow_branch_creation=False)
    assert reuse.materialize(resumed).worktree_path == target
    assert len(hook_log.read_text(encoding="utf-8").splitlines()) == 1
    (target / "说明.txt").write_text("worktree edit\n", encoding="utf-8")
    assert not git(root, "status", "--porcelain")
    assert (root / "说明.txt").read_text(encoding="utf-8") == "synthetic\n"


def test_git_for_windows_handles_distant_private_worktrees():
    from pathlib import PureWindowsPath

    from auto_pm.infrastructure.git_worktree_path import worktree_add_args

    source = PureWindowsPath("C:/demo")
    distant = PureWindowsPath("D:/") / ("合成资料" * 20) / "run-123"
    options = ("-b", "codex/demo")
    args = worktree_add_args(source, distant, options, "HEAD", error_type=RuntimeError)
    assert args == (
        "-c", "core.longpaths=true", "-C", str(distant.parent), "--git-dir=C:/demo/.git",
        f"--work-tree={source}", "worktree", "add", *options, "--", distant.name, "HEAD",
    )
    with pytest.raises(RuntimeError, match="Git for Windows"):
        worktree_add_args(source / ("合成资料" * 20), distant, options, "HEAD", error_type=RuntimeError)


def test_windows_discovery_counts_utf16_units_and_refuses_an_unusable_private_cabinet():
    from pathlib import PureWindowsPath

    from auto_pm.infrastructure.git_worktree_path import (
        compact_run_station_name,
        fits_windows_git_discovery,
        worktree_add_args,
    )

    source = PureWindowsPath("C:/synthetic")
    # Non-BMP characters occupy two UTF-16 code units in the native Windows pathname.
    cabinet = source / ("目录🚦" * 55)
    slug = "run-plan-0123456789abcdef"
    target = cabinet / slug
    assert not fits_windows_git_discovery(source, target)
    compact = cabinet / compact_run_station_name(slug)
    assert fits_windows_git_discovery(source, compact)
    with pytest.raises(RuntimeError, match="启动时"):
        worktree_add_args(source, cabinet / "too-deep" / compact.name, ("-b", "demo"), "HEAD", error_type=RuntimeError)


def test_compact_run_checks_its_original_receipt_and_preserves_occupied_directories(tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import Mock

    from auto_pm.application.core import agent_worktree_service as agents, worktree_policy_service as policy_module
    from auto_pm.infrastructure.git_worktree_path import compact_run_station_name

    # Activate the Windows discovery boundary on other platforms as well; Git and disk operations stay real.
    monkeypatch.setattr(policy_module, "fits_windows_git_discovery", lambda root, target: target.name.startswith("~"))
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "Synthetic profile"))
    root = tmp_path / "synthetic"
    root.mkdir()
    subprocess.run(["git", "-C", str(root), "init", "-qb", "main"], check=True, capture_output=True)
    project = root / "SW-2026-008_Synthetic"
    project.mkdir()
    (project / ".copier-answers.yml").write_text(
        json.dumps({"project_id": "SW-2026-008", "project_name": "Synthetic", "stack": "python"}), encoding="utf-8")
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({
        "schema_version": "workspace-registry.v1", "projects": [{"project_id": "SW-2026-008",
        "project_root": project.name, "development_root": project.name}]}), encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "baseline", "--allow-empty"], check=True, capture_output=True)
    policy = policy_module.WorktreePolicyService(root)
    run_id = "RUN-PLAN-0123456789ABCDEF"
    def select():
        return policy.select(run_id=run_id, allow_branch_creation=True, force_isolation=True)

    selected = select()
    assert selected.worktree_path.name == compact_run_station_name(run_id.lower())
    assert selected.branch_name == "codex/" + run_id.lower()
    legacy = selected.worktree_path.with_name(run_id.lower())
    legacy.mkdir(parents=True)
    (legacy / "original.txt").write_text("kept")
    with pytest.raises(policy_module.WorktreePolicyError, match="已存在"):
        select()
    assert (legacy / "original.txt").read_text() == "kept"
    legacy.rename(legacy.with_name("archived-by-synthetic-owner"))
    policy.materialize(selected)
    with pytest.raises(policy_module.WorktreePolicyError, match="已存在"):
        select()

    state = Mock(return_value="RUNNING")
    stations = agents.AgentWorktreeService(root, run_state=state)
    monkeypatch.setattr(agents, "caller_agent", lambda: "")
    station = stations._inspect(selected.worktree_path, registered=True, branch=selected.branch_name, head=selected.git_head)
    assert station.kind == "run-plan" and not stations._sweep_verdict(station, None).remove
    state.assert_called_once_with(run_id)
    assert not stations._sweep_verdict(replace(station, branch="codex/run-other"), None).remove
    state.assert_called_once()

    from click.testing import CliRunner
    from auto_pm.ui.cli.__main__ import cli

    installed = CliRunner().invoke(cli, ["-w", str(root), "git-hook", "install"])
    assert installed.exit_code == 0, installed.output

    def git_hook(path, actor):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("CODEX_") and key not in (*AGENT_MARKERS, "AI_AGENT")}
        env["AUTO_PM_AGENT"] = actor
        return subprocess.run(["git", "-C", str(path), "hook", "run", "pre-commit"],
                              env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=45)

    # Real installed pre-commit, Git branch and linked-worktree registration.
    receipt = git_hook(selected.worktree_path, "gemini")
    assert receipt.returncode == 0, receipt.stderr
    subprocess.run(["git", "-C", str(selected.worktree_path), "switch", "-qc", "codex/run-other"], check=True)
    refused = git_hook(selected.worktree_path, "gemini")
    assert refused.returncode != 0 and "station-branch-mismatch" in refused.stderr, refused.stderr

    for name, slug in (("codex", "agent-hook"), ("run-desk-plain", "run-desk-plain"),
                       (compact_run_station_name("run-desk-compact"), "run-desk-compact")):
        path = selected.worktree_path.with_name(name)
        subprocess.run(["git", "-C", str(root), "worktree", "add", "-q", "-b", "codex/" + slug, str(path), "HEAD"],
                       check=True, capture_output=True)
        refused = git_hook(path, "gemini")
        assert refused.returncode != 0 and "auto-pm pre-commit" in refused.stderr, refused.stderr
        event = json.loads((root / ".auto-pm/logs/station-ops.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        assert event["station"] == name and event["reason"] == "cross-station-mismatch"
        if name == "codex":
            owned = git_hook(path, "codex")
            assert owned.returncode == 0, owned.stderr

    # Matching the leaf and branch in an unrelated Git repository cannot impersonate the original station.
    from auto_pm.infrastructure.git_hook_enforcer import _enforce_station_ownership

    foreign_repo = tmp_path / "unrelated"
    foreign_repo.mkdir()
    subprocess.run(["git", "-C", str(foreign_repo), "init", "-qb", "main"], check=True)
    subprocess.run(["git", "-C", str(foreign_repo), "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "separate"], check=True)
    slug = "run-plan-fedcba9876543210"
    foreign = selected.worktree_path.with_name(compact_run_station_name(slug))
    subprocess.run(["git", "-C", str(foreign_repo), "worktree", "add", "-qb", "codex/" + slug, str(foreign)], check=True)
    assert _enforce_station_ownership(foreign, root) == 1


def test_stale_or_different_owner_cannot_change_the_two_cards(two_cards):
    root, store, pid, a, b, pin, second_pin = two_cards
    service = PmCockpitService(root)
    board, = service.snapshot().boards
    active, = board.active
    target, = board.waiting
    assert target.can_focus and target.mission_id == b.mission_id
    args = (pid, target.mission_id, target.version, active.mission_id, active.version)
    for version, prior, prior_version, proof in (
        (target.version, active.mission_id, active.version, second_pin),
        (target.version + 1, active.mission_id, active.version, pin),
        (target.version, active.mission_id, active.version + 1, pin),
        (target.version, "", 0, pin),
    ):
        with pytest.raises(PmCockpitError):
            service.focus_manual_ticket(pid, target.mission_id, version, prior, prior_version, "A has a checkpoint", proof)
        assert store.get_mission(a.mission_id).state == "ACTIVE"
        assert store.get_mission(b.mission_id).state == "AWAITING_APPROVAL"
    with pytest.raises(PmCockpitError):
        service.focus_manual_ticket("OTHER-PROJECT", *args[1:], "A has a checkpoint", pin)
    expired = store.get_mission(b.mission_id).authority.expires_at + timedelta(seconds=1)
    future = PmCockpitService(root, now=lambda: expired)
    assert not future.snapshot().boards[0].waiting[0].can_focus
    with pytest.raises(PmCockpitError, match="有效期"):
        future.focus_manual_ticket(*args, "A has a checkpoint", pin)
    assert store.get_mission(a.mission_id).state == "ACTIVE"



def test_qt_operator_selects_b_and_preserves_a_checkpoint(two_cards):
    root, store, _, a, b, pin, _ = two_cards
    # A fresh process reproduces desktop Qt lifetimes regardless of the parent suite's QCoreApplication.
    script = r"""
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QObject, QPoint, Qt, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import auto_pm
from auto_pm.ui.boss_qml_window import build_cockpit_bridge, shutdown_cockpit

app = QApplication([])
bridge = build_cockpit_bridge(sys.argv[2])
engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
engine.load(QUrl.fromLocalFile(str(Path(auto_pm.__file__).parent / "ui/qml/boss_main.qml")))
win, = engine.rootObjects()
field = win.findChild(QObject, "humanProofInput")
summary = win.findChild(QObject, "focusCheckpointSummary")
dialog = win.findChild(QObject, "humanProofDialog")
submit = win.findChild(QObject, "humanProofSubmit")
def visual(item, name):
    if item.objectName() == name and item.isVisible(): return item
    for child in item.childItems():
        found = visual(child, name)
        if found is not None: return found
def until(check):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        result = check()
        if result: return result
        QTest.qWait(25)
        time.sleep(.012)
    raise AssertionError((win.property("actionAlert"),win.property("statusMessage")))
def click(item):
    pos = item.mapToScene(item.boundingRect().center())
    if not 0 < pos.y() < win.height():
        scroll = item.parentItem()
        while scroll and scroll.property("contentY") is None: scroll = scroll.parentItem()
        assert scroll
        scroll.setProperty("contentY", max(0, scroll.property("contentY") + pos.y() - win.height()/2))
        QTest.qWait(60)
        pos = item.mapToScene(item.boundingRect().center())
    QTest.mouseClick(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(round(pos.x()),round(pos.y())))
button = until(lambda: visual(win.contentItem(), "focusManualTicketButton"))
click(button)
until(lambda: dialog.property("opened"))
assert dialog.property("action") == "focus" and dialog.property("targetId") == sys.argv[3]
assert not submit.isEnabled() and summary.isVisible()
QTest.keyClick(win, Qt.Key.Key_Escape)
until(lambda: not dialog.property("opened"))
click(button)
until(lambda: dialog.property("opened"))
pin = sys.stdin.readline().strip()
field.setProperty("text", pin)
assert field.property("displayText") != pin and not submit.isEnabled()
summary.setProperty("text", "Synthetic A drawing saved, next check line 2")
assert submit.isEnabled()
click(submit)
until(lambda: "等待授权主办领取" in win.property("statusMessage") or
              not visual(win.contentItem(), "focusManualTicketButton"))
assert not win.property("actionAlert"), win.property("actionAlert")
assert not field.property("text") and pin not in str(win.property("snapshot"))
assert bridge.metaObject().indexOfSlot("confirmAcceptance(QString)") >= 0
assert win.close()
assert shutdown_cockpit(engine, bridge)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", script, str(Path(auto_pm.__file__).resolve().parent.parent),
         str(root), b.mission_id],
        cwd=root, input=pin + "\n", capture_output=True, text=True, encoding="utf-8", timeout=75,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
    )
    assert result.returncode == 0, result.stderr.replace(pin, "[redacted]")
    board = store.list_missions_by_board(a.subject_project_id)
    assert [m.mission_id for m in board.active] == [b.mission_id]
    parked, = board.parked
    assert parked.mission.mission_id == a.mission_id and "line 2" in parked.checkpoint_summary
    assert not store.list_runs(b.work_id)
