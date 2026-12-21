"""Read-only planning and first-claim hints on synthetic Git projects."""
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_agent_onboard import _bind_synthetic_spec_vault as python_only
from test_agent_onboard import _snapshot_tree
from test_desk_claim_states import REQ, invoke
from test_installed_role_orient import _bind_synthetic_spec_vault, _init_registered_project
from test_m2_desk_handoff import PID, PIN

from auto_pm.application.core.agent_desk import AgentDeskService
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.approval_proof_service import ApprovalProofService
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.contracts.continuity import RunState, WorkState
from auto_pm.contracts.mission import MissionState
from auto_pm.contracts.pm_cockpit import PmCockpitSnapshot
from auto_pm.infrastructure.continuity_store import ContinuityStore


def visible_next_step(evidence: dict[str, Any]) -> str:
    """Open the shipped drawer in a fresh Qt process and read the rendered next-step line."""
    child = r"""
import json, sys
from pathlib import Path
from PySide6.QtCore import QPointF, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest
import auto_pm

app = QGuiApplication([])
view = QQuickView()
view.setResizeMode(QQuickView.SizeRootObjectToView)
view.resize(820, 900)
qml = Path(auto_pm.__file__).parent / "ui/qml/components/EvidenceDrawer.qml"
view.setSource(QUrl.fromLocalFile(str(qml)))
drawer = view.rootObject()
assert drawer, view.errors()
drawer.openEvidence(json.load(sys.stdin))
view.show()
assert QTest.qWaitForWindowExposed(view)
QTest.qWait(30)
items = drawer.childItems()[0].childItems()
heading, = [i for i, item in enumerate(items) if item.property("text") == "下一步"]
line = items[heading + 1]
assert line.isVisible() and not line.property("truncated")
assert line.height() >= line.property("contentHeight") > 0
assert line.width() >= line.property("contentWidth") > 0
pos = line.mapToScene(QPointF())
assert 0 <= pos.y() <= view.height() - line.height()
assert 0 <= pos.x() <= view.width() - line.width()
print(json.dumps(line.property("text")))
view.close()
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", child],
        input=json.dumps(evidence), text=True, encoding="utf-8", capture_output=True, timeout=30,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
    )
    assert result.returncode == 0, result.stderr
    text = str(json.loads(result.stdout))
    print("Qt", evidence["resume"]["state"], text)
    return text


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    return tmp_path


def plan(root: Path, path: str, *, dry: bool = False, status: int = 0) -> str:
    return str(invoke(
        root, "pm", "plan", "--project-id", PID, "--request-id", REQ,
        "--objective", "Review sample", "--acceptance", "Check value", "--kind", "iteration",
        "--domain", "SCPT", "--scope", path, "--declared-dirty", path, "--risk", "value",
        "--non-goal", "network", "--allowed-provider", "codex", "--original-request", "Review sample",
        "--safety-circuit", "否", "--check", "git -C {worktree} diff --check => 0", "--rollback", "Restore sample",
        *(["--dry-run"] if dry else []), status=status,
    ))


@pytest.mark.parametrize("case", ["missing-domain", "missing-document", "complete"])
def test_preview_before_ledger(isolated_env: Path, case: str) -> None:
    root = isolated_env / "demo"
    _init_registered_project(root, pid=PID, pin=PIN, stack="unknown")
    vault = (python_only if case == "missing-domain" else _bind_synthetic_spec_vault)(isolated_env)
    if case == "missing-document":
        (vault / "PLC-101.md").unlink()
    store = ContinuityStore(root)
    assert not store.ledger_exists()
    before = _snapshot_tree(root), _snapshot_tree(vault)
    result = plan(root, f"{PID}/note.txt", dry=True, status=0 if case == "complete" else 1)
    assert not store.ledger_exists()
    assert before == (_snapshot_tree(root), _snapshot_tree(vault))
    if case == "complete":
        data = json.loads(result)
        assert data["schema_version"] == "pm-plan-dry-run.v1" and data["ok"] and data["dry_run"]
    else:
        assert '"ok": true' not in result and "规范" in result
        assert ("plc" if case == "missing-domain" else "PLC-101") in result
    print("plan", case, "no ledger, project and vault unchanged")


@pytest.mark.parametrize("stack", ["unknown", "python", "plc"])
def test_first_claim_board(isolated_env: Path, stack: str, monkeypatch: pytest.MonkeyPatch) -> None:
    root = isolated_env / "team"
    _init_registered_project(root, pid=PID, pin=PIN, stack=stack)
    vault = _bind_synthetic_spec_vault(isolated_env)
    store = ContinuityStore(root)
    store.initialize("2026-01-01T00:00:00Z", "fixture")
    path = f"{PID}/app.py" if stack == "python" else f"{PID}/note.txt"
    submitted = json.loads(plan(root, path))
    dashboard = PmCockpitService(root)

    def snapshot() -> PmCockpitSnapshot:
        before = _snapshot_tree(root), _snapshot_tree(vault)
        view = dashboard.snapshot()
        assert before == (_snapshot_tree(root), _snapshot_tree(vault))
        assert len(view.projects) == len(view.boards) == 1, view.notices
        return view

    pending = snapshot()
    # Read projections only. No approval, identity, credential, focus or execution is created.
    assert pending.pending_cards[0].plan_hash == submitted["plan_hash"]
    before = _snapshot_tree(root), _snapshot_tree(vault)
    facts = dashboard._snapshot_facts(PID)
    row: Any = SimpleNamespace(
        mission_id="SYNTHETIC-VIEW", subject_project_id=PID, title="Sample", root_work_id="",
        state=MissionState.AWAITING_APPROVAL,
        authority=SimpleNamespace(decision_id="", change_id="", routing=SimpleNamespace(allowed_providers=("codex",))),
    )
    waiting = dashboard._project_workstation(row, facts)[0]
    projected = replace(facts, missions=(row,))
    monkeypatch.setattr(dashboard, "_facts", lambda project_id: projected)
    selection = dashboard.evidence(PID)
    assert selection.resume.state == "WAITING_FOR_USER" and selection.resume.user_action == "NONE"
    assert visible_next_step(selection.model_dump(mode="json")) == "工单已批准，等待负责人在任务看板选择。"
    row.state = MissionState.ACTIVE
    active = dashboard._card(
        dashboard._mapping(PID), replace(facts, missions=(row,)), ApprovalProofService(root).cockpit_readiness(), (),
    )
    desk = AgentDeskService(root)
    role = desk._resolve_role_guidance(PID, "desk:SYNTHETIC-VIEW")
    assert before == (_snapshot_tree(root), _snapshot_tree(vault))
    print(stack, "waiting", waiting, "role", role["status"])
    if stack == "unknown":
        assert "暂不能领单" in waiting and "暂不能领单" in active.next_user_action
    first = desk._first_claim_guidance(role, active=True)
    queued = desk._first_claim_guidance(role, active=False)
    if stack == "unknown":
        assert first["next_action"] == queued["next_action"] == "REVIEW_EXECUTION_STACK"
        assert first["reason"] == waiting
        assert role["status"] == "unresolved"
        for text in (waiting, active.next_user_action, pending.projects[0].verification, pending.pending_cards[0].claim_notice):
            assert "暂不能领单" in text and "技术栈" in text and "核对" in text
    else:
        assert waiting == "待领单"
        assert first["next_action"] == "CLAIM" and queued["next_action"] == "AWAIT_OWNER_FOCUS"
        assert role["role_id"] == ("fullstack-engineer" if stack == "python" else "plc-electrical-engineer")
        assert not pending.pending_cards[0].claim_notice
        assert active.next_user_action == "等待 codex 领取"
        detail = dashboard.evidence(PID)
        assert detail.resume.state == "MONITORING"
        assert visible_next_step(detail.model_dump(mode="json")) == "已授权，等待执行或验证流转，无需操作。"
    assert before == (_snapshot_tree(root), _snapshot_tree(vault))


@pytest.mark.parametrize("station", ["first", "ready", "running"])
def test_onboard_unknown_first_claim(isolated_env: Path, monkeypatch: pytest.MonkeyPatch, station: str) -> None:
    # As in test_onboard_missing_checkpoint_requires_review_in_all_formats, inject only a view row.
    root = isolated_env / "team"
    _init_registered_project(root, pid=PID, pin=PIN, stack="unknown")
    _bind_synthetic_spec_vault(isolated_env)
    store = ContinuityStore(root)
    store.initialize("2026-01-01T00:00:00Z", "fixture")
    inspect = AgentOnboardService._inspect_ledger

    def project(service: AgentOnboardService, project_id: str, **kwargs: Any) -> tuple[bool, dict[str, Any], str]:
        present, orders, error = inspect(service, project_id, **kwargs)
        assert present and not error and orders["zero_orders"]
        orders.update(zero_orders=False, active_missions=[{
            "mission_id": "MIS-SYN", "request_id": REQ, "state": "ACTIVE", "change_id": "CHG-SYN",
            "run_id": "", "checkpoint_id": "", "checkpoint_summary": "", "workstation_path": "",
            "workstation_owner": "", "workstation_branch": "", "workstation_status": "待领单",
            "approved_specifications": [], "specification_verification": "unverified",
            "scope_paths": ["note.txt"], "declared_dirty_paths": ["note.txt"],
            "acceptance_criteria": ["Check text"], "resume_action": "CLAIM_ORDER",
        }])
        if station != "first":
            orders["confirmed_intent_role"] = "fullstack-engineer"
            orders["active_missions"][0].update(
                run_id="RUN-SYN", workstation_owner="manual:synthetic", workstation_path="synthetic/station",
                workstation_branch="synthetic", workstation_status="工位已准备，待领单" if station == "ready" else "工位已开",
                resume_action="RETRY_CLAIM" if station == "ready" else "RESUME_WORKSTATION",
            )
        return present, orders, error

    monkeypatch.setattr(AgentOnboardService, "_inspect_ledger", project)
    args = ("agent", "onboard", "--project-id", PID)
    before = _snapshot_tree(root)
    raw = json.loads(invoke(root, *args, "--json"))
    human, report = invoke(root, *args), invoke(root, *args, "--report")
    assert before == _snapshot_tree(root)
    print("onboard", raw["next_action"])
    if station != "first":
        (row,) = raw["resume_pointers"]["missions"]
        assert row["run_id"] == "RUN-SYN"
        assert row["resume_action"] == ("RETRY_CLAIM" if station == "ready" else "RESUME_WORKSTATION")
        assert raw["next_action"] == ("RETRY_ORIGINAL_CLAIM" if station == "ready" else "REVIEW_RESUME_CONDITIONS")
        assert all("暂不能领单" not in text for text in (human, report))
        return
    assert raw["next_action"] == "REVIEW_EXECUTION_STACK"
    for text in (human, report, json.dumps(raw, ensure_ascii=False)):
        assert "技术栈" in text and "暂不能领单" in text and REQ in text
        assert "待领单" not in text and "CLAIM_ORDER" not in text

    # Project the same selected order into the card and drawer, without persisting an approval.
    (row,) = raw["resume_pointers"]["missions"]
    mission: Any = SimpleNamespace(
        mission_id=row["mission_id"], subject_project_id=PID, title="Sample", root_work_id="",
        state=MissionState.ACTIVE, authority=SimpleNamespace(
            decision_id="", change_id=row["change_id"], routing=SimpleNamespace(allowed_providers=("codex",)),
        ),
    )
    dashboard = PmCockpitService(root)
    facts = replace(dashboard._facts(PID), missions=(mission,))
    monkeypatch.setattr(dashboard, "_snapshot_facts", lambda project_id: facts)
    monkeypatch.setattr(dashboard, "_facts", lambda project_id: facts)
    (card,) = dashboard.snapshot().projects
    detail = dashboard.evidence(PID)
    assert before == _snapshot_tree(root)
    assert detail.focus.mission_id == card.mission_id == row["mission_id"] == "MIS-SYN"
    print("same order", card.mission_id, card.next_user_action, detail.resume.state, detail.resume.reason)
    assert card.next_user_action == row["workstation_status"] == detail.resume.reason
    assert detail.resume.state == "NEEDS_REVIEW" and detail.resume.user_action == "NONE"
    assert visible_next_step(detail.model_dump(mode="json")) == card.next_user_action

    # Existing intent or Run must retain its own guidance even on this unknown stack.
    with monkeypatch.context() as patch:
        patch.setattr(dashboard._store, "get_execution_intent", lambda key: object())
        assert dashboard.evidence(PID).resume.state == "MONITORING"
    work: Any = SimpleNamespace(work_id="WORK-SYN", title="Sample", state=WorkState.IN_PROGRESS, owner="synthetic")
    mission.root_work_id = work.work_id
    for state, reason in (
        (RunState.READY, "尚无启动确认。"),
        (RunState.RUNNING, "执行已启动，驾驶舱正在处理，无需操作。"),
    ):
        run: Any = SimpleNamespace(run_id="RUN-SYN", state=state)
        facts = replace(
            facts, works=(work,), runs_by_work={work.work_id: (run,)},
            started_run_ids=frozenset({run.run_id}) if state is RunState.RUNNING else frozenset(),
        )
        detail = dashboard.evidence(PID)
        assert detail.focus.run_id == run.run_id
        assert detail.resume.state == "MONITORING" and detail.resume.reason == reason
        assert visible_next_step(detail.model_dump(mode="json")) == reason
    assert before == _snapshot_tree(root)


@pytest.mark.parametrize(("state", "action", "label"), [
    ("MONITORING", "NONE", ""),
    ("WAITING_FOR_USER", "NONE", ""),
    ("NEEDS_REVIEW", "NONE", ""),
    ("NO_ACTIVE_WORK", "NONE", ""),
    ("NEEDS_REVIEW", "REVIEW_ESCALATION", "需要您查看并决策"),
    ("WAITING_FOR_USER", "CONFIRM_START", "确认开工"),
    ("WAITING_FOR_USER", "CONFIRM_ACCEPTANCE", "确认最终验收"),
    ("WAITING_FOR_USER", "RETRY_SYNC", "重试同步"),
])
def test_drawer_other_actions(isolated_env: Path, state: str, action: str, label: str) -> None:
    resume = {"state": state, "user_action": action, "reason": "合成对照"}
    assert visible_next_step({"resume": resume}) == "合成对照" + (f"  （{label}）" if label else "")


@pytest.mark.parametrize(("stack", "business", "role"), [
    ("python", "", "fullstack-engineer"), ("plc", "", "plc-electrical-engineer"),
    ("unknown", "spec_center", "spec-governance"), ("unknown", "", ""),
])
def test_claim_role_matches_dispatch(stack: str, business: str, role: str) -> None:
    from auto_pm.application.core.first_claim import claim_role

    actual, issue = claim_role(stack, business)
    assert actual == role and bool(issue) == (not role)


def test_plan_rechecks_documents_and_keeps_original_binding(isolated_env: Path) -> None:
    root = isolated_env / "team"
    _init_registered_project(root, pid=PID, pin=PIN, stack="python")
    vault = _bind_synthetic_spec_vault(isolated_env)
    store = ContinuityStore(root)
    store.initialize("2026-01-01T00:00:00Z", "fixture")
    path = f"{PID}/app.py"
    before = _snapshot_tree(root)
    assert json.loads(plan(root, path, dry=True))["ok"]
    assert before == _snapshot_tree(root)
    plan(root, path)
    original = store.get_planning_draft_specs(REQ)
    assert original[0][2] == "1.0"
    policy, index = vault / "PY-101.md", vault / "spec_registry.json"
    policy.write_text(policy.read_text(encoding="utf-8").replace("1.0", "2.0"), encoding="utf-8")
    registry = json.loads(index.read_text(encoding="utf-8"))
    registry["specs"]["PY-101"]["version"] = "2.0"
    index.write_text(json.dumps(registry), encoding="utf-8")
    before = _snapshot_tree(root), _snapshot_tree(vault)
    assert "PY-101" in plan(root, path, dry=True, status=1)
    assert before == (_snapshot_tree(root), _snapshot_tree(vault))
    assert "PY-101" in plan(root, path, status=1)
    assert store.get_planning_draft_specs(REQ) == original
    assert not store.list_missions(PID)
