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
