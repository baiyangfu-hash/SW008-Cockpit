"""Exercise the same read-only handoff for a GUI scope and a CLI order with no inbox item."""

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeError
from auto_pm.application.core.work_registry_service import WorkRegistryService
from auto_pm.contracts.continuity import WorkKind
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.desk_store import DeskStore
from auto_pm.ui.cli.__main__ import cli

PID = "SW-2099-812"
PIN = "synthetic-handoff-pin"
REQUEST = "REQ-SYNTHETIC-DESK"
PREDECESSOR = "WORK-HANDOFF-PREDECESSOR"
WORDS = "Improve the synthetic sample"
CRITERION = "Compare the sample with its baseline"
CHECK = "git -C {worktree} diff --check"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "synthetic engineering studio"
    folder = root / PID
    folder.mkdir(parents=True)
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)

    def put(file, data):
        path = root / file
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    put(REGISTRY, {"schema_version": "workspace-registry.v1", "projects": [
        {"project_id": PID, "project_root": PID, "development_root": PID},
    ]})
    put(f"{PID}/.copier-answers.yml", {"project_id": PID, "project_name": "Synthetic handoff",
                                       "stack": "python", "business_line": "SW"})
    put(f"{PID}/sample.py", "value = 1\n")
    put(f"{PID}/review.md", "Independent synthetic review\n")
    vault = "00_Obsidian_Base全局规范文件仓库/"
    put(vault + "sample.md", "# Test policy\n")
    put(vault + "spec_registry.json", {"specs": {"TEST-001": {
        "domain": "python", "lifecycle": "stable", "version": "1.0.0", "canonical_path": vault + "sample.md",
    }}})
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    ApprovalProofService(root).write_working_keys([make_key("Synthetic owner", PIN, n=1024)])
    for args in (["add", "."], ["-c", "user.name=Synthetic", "-c", "user.email=fixture@example.invalid",
                                "commit", "-qm", "Synthetic project"]):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    ContinuityStore(root).initialize("2026-01-01T00:00:00Z", "fixture")
    AgentRegistryService(root).register("gemini")
    return root


def _file_daily_order(workspace, desk, predecessor_file):
    WorkRegistryService(workspace).create_work(
        work_id=PREDECESSOR, subject_project_id=PID, kind=WorkKind.TEST, owner="synthetic", title="Prior review",
        scope_paths=[predecessor_file], source_fingerprint=PREDECESSOR, idempotency_key=PREDECESSOR, read_only=True)
    note = desk.record(PID, WORDS, request_id=REQUEST)
    item = desk.propose(PID, note["note_id"], files=["sample.py"], acceptance=[CRITERION])
    desk.decide(PID, item["item_id"], item["ticket_hash"], pin=PIN)
    assert "gemini" in desk.prefill(PID, item["item_id"])["available_providers"]
    fields = dict(risks=["A description might drift"], non_goals=["Changing other projects"],
                  safety_circuit="否", acceptance_checks=[{"command": CHECK, "expected_exit_code": 0}],
                  rollback="Restore sample.py from the baseline", adapter="manual", approved_model="manual",
                  allowed_providers=["gemini"], prerequisite_work_ids=[PREDECESSOR])
    with pytest.raises(PmIntakeError, match="名册"):
        desk.submit_scope(PID, item["item_id"], item["ticket_hash"], {**fields, "allowed_providers": ["absent"]})
    return desk.submit_scope(PID, item["item_id"], item["ticket_hash"], fields)


@pytest.mark.parametrize("source", ["daily", "cli"])
def test_approved_order_exposes_original_request_and_same_installation(workspace, source):
    desk = DailyTriageService(workspace)
    cockpit = PmCockpitService(workspace)
    file = f"{PID}/sample.py"
    prerequisites = ()
    if source == "daily":
        plan = _file_daily_order(workspace, desk, f"{PID}/review.md")
        prerequisites = (PREDECESSOR,)
    else:
        result = CliRunner().invoke(cli, ["-w", str(workspace), "pm", "plan", "--project-id", PID,
            "--request-id", REQUEST, "--objective", WORDS, "--original-request", WORDS, "--kind", "iteration",
            "--acceptance", CRITERION, "--scope", file, "--declared-dirty", file, "--safety-circuit", "否",
            "--check", CHECK + " => 0", "--risk", "A description might drift", "--non-goal", "Changing other projects",
            "--rollback", "Restore baseline", "--allowed-provider", "gemini"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        plan = json.loads(result.output)
        assert desk.queue(PID)["items"] == []
    pending, = cockpit.snapshot().pending_cards
    assert (pending.request_id, pending.plan_hash, pending.allowed_providers, pending.prerequisite_work_ids) == (
        REQUEST, plan["plan_hash"], ("gemini",), prerequisites)
    approved = PmFacadeService(workspace).approve_pending_planning_scope_card(
        REQUEST, expected_plan_hash=plan["plan_hash"], approver="", approval_evidence_ref="", approval_pin=PIN)
    board, = cockpit.snapshot().boards
    assert board.desk_providers[approved.mission_id] == ("gemini",)
    handoff = desk.desk_handoff(PID, approved.mission_id)
    assert (handoff["request_id"], handoff["project_id"], handoff["mission_id"], handoff["work_id"]) == (
        REQUEST, PID, approved.mission_id, approved.work_id)
    assert handoff["allowed_providers"] == ["gemini"] and handoff["plan_hash"] == pending.plan_hash
    assert handoff["argv"][-7:] == ["agent", "desk", "orient", "--project-id", PID, "--request-id", REQUEST]
    assert Path(handoff["argv"][handoff["argv"].index("--control-root")+1]) == workspace
    assert PIN not in json.dumps(handoff)
    assert not ContinuityStore(workspace).list_runs(approved.work_id, include_terminal=True)


def test_open_predecessor_on_same_file_denies_claimable_order(workspace):
    file = f"{PID}/sample.py"
    desk = DailyTriageService(workspace)
    plan = _file_daily_order(workspace, desk, file)
    original = (workspace / file).read_bytes()
    worktrees = ["git", "-C", str(workspace), "worktree", "list", "--porcelain"]
    before = subprocess.check_output(worktrees)

    with pytest.raises(PmFacadeError, match="路径冲突"):
        PmFacadeService(workspace).approve_pending_planning_scope_card(
            REQUEST, expected_plan_hash=plan["plan_hash"], approver="", approval_evidence_ref="", approval_pin=PIN,
        )

    store = DeskStore(workspace)
    with pytest.raises(ContinuityStoreError):
        store.approved_order(PID, REQUEST)
    assert [work.work_id for work in store.list_works(PID, include_terminal=True)] == [PREDECESSOR]
    assert not store.list_runs(PREDECESSOR, include_terminal=True)
    assert subprocess.check_output(worktrees) == before
    assert (workspace / file).read_bytes() == original


def test_scope_editor_sends_chosen_provider_and_dependencies(tmp_path):
    """Exercise the shipping QML form without a database, registration or authorization."""
    import os
    import sys

    import auto_pm

    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QObject, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine
from auto_pm.ui import boss_qml_window
app = QGuiApplication([])
engine = QQmlEngine()
source = Path(boss_qml_window.__file__).parent / "qml/components/DailyScopeEditor.qml"
component = QQmlComponent(engine, QUrl.fromLocalFile(str(source)))
assert component.isReady(), component.errorString()
scope = {"scope":["demo.txt"], "declared":["demo.txt"], "acceptance_criteria":[], "available_providers":["codex","gemini"]}
form = component.createWithInitialProperties({"scope":scope})
assert form is not None, component.errorString()
def control(name):
    result = form.findChild(QObject, name)
    assert result is not None, name
    return result
def choose(name, index):
    assert control(name).setProperty("currentIndex", index)
choose("dailyScopeAdapter", 1)
assert form.property("isDesk") is True
assert not control("submitDailyScope").property("enabled")
choose("dailyDeskProvider", 1)
assert control("dailyDeskProvider").property("currentText") == "gemini"
assert control("dailyDeskPrerequisites").setProperty("text", "WORK-DEPA\\nWORK-DEPB")
assert control("submitDailyScope").property("enabled")
received = []
form.submit.connect(lambda result: received.append(result.toVariant() if hasattr(result, "toVariant") else result))
form.submitFields()
assert received[-1]["adapter"] == received[-1]["approved_model"] == "manual"
assert received[-1]["allowed_providers"] == ["gemini"] and received[-1]["prerequisite_work_ids"] == ["WORK-DEPA","WORK-DEPB"]
choose("dailyScopeAdapter", 0)
form.submitFields()
assert received[-1]["allowed_providers"] == received[-1]["prerequisite_work_ids"] == []
"""
    root = str(Path(auto_pm.__file__).resolve().parent.parent)
    result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", script, root], cwd=tmp_path,
                            env=dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software"),
                            capture_output=True, text=True, encoding="utf-8", timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("caller", ["linked", "project-directory"])
def test_daily_scope_validates_physical_project_in_selected_checkout(workspace, tmp_path, monkeypatch, caller):
    """A project directory and a linked station resolve differently; both keep the original ledger."""
    from auto_pm.application.core import pm_intake_service

    selected = workspace / PID
    if caller == "linked":
        selected = tmp_path / "linked"
        subprocess.run(["git", "-C", str(workspace), "worktree", "add", "--detach", str(selected), "HEAD"],
                       check=True, capture_output=True)
        selected_project = selected / PID
    else:
        selected_project = selected
    real_guard = pm_intake_service.require_safe_workspace_path
    checked = []
    def record_guard(root, path, *, label):
        target = real_guard(root, path, label=label)
        if label == "范围文件":
            checked.append(target)
        return target
    monkeypatch.setattr(pm_intake_service, "require_safe_workspace_path", record_guard)
    desk = DailyTriageService(workspace, workspace_root=selected)
    draft = _file_daily_order(workspace, desk, f"{PID}/review.md")
    assert draft["request_id"] == REQUEST and draft["status"] == "AWAITING_REVIEW"
    assert set(checked) == {workspace / PID / "sample.py", selected_project / "sample.py"}
    assert not (selected / ".auto-pm/continuity.db").exists()

    if caller == "linked":
        from auto_pm.infrastructure.control_root_guard import ControlRootGuardError

        def unavailable(root, path, *, label):
            if root == selected_project and label == "范围文件":
                raise ControlRootGuardError("所选工位文件无法核验")
            return real_guard(root, path, label=label)

        monkeypatch.setattr(pm_intake_service, "require_safe_workspace_path", unavailable)
        item, = desk.queue(PID)["items"]
        with pytest.raises(PmIntakeError, match="所选工位文件无法核验"):
            desk.submit_scope(PID, item["item_id"], item["ticket_hash"], {"adapter": "manual", "approved_model": "manual"})
        saved, = ContinuityStore(workspace).list_pending_planning_scope_cards(PID)
        assert saved.card.plan_hash == draft["plan_hash"] and saved.revision == draft["revision"]
