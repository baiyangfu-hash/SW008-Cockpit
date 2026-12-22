"""Read-only status on disposable Git histories. No owner session or credentials required."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_agent_onboard import _child_env
from test_agent_onboard import isolated_profile as isolated_profile
from test_agent_onboard import plain_synthetic_path as plain_synthetic_path
from test_m1_studio_cli import make_project
from test_studio_enrollment import ONE, TWO, fixture_head, snapshot
from test_studio_enrollment import project as project

from auto_pm.app_context import AppContext
from auto_pm.application.core.approval_proof_service import (
    REGISTRY_RELATIVE_PATH,
    ApprovalProofError,
    ApprovalProofService,
    registry_text,
)
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui import studio_enrollment
from auto_pm.ui.cli.__main__ import cli


def _git(root, *args):
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Synthetic",
            "-c",
            "user.email=synthetic@example.invalid",
            *args,
        ],
        capture_output=True,
        check=True,
        timeout=15,
    )


def _scenario(root, pid, case):
    policy = ApprovalProofService(root)
    if case in ("new", "shallow-empty"):
        return pid
    if case == "shallow-working":
        # This inert file already exists in the restored sample. A shallow
        # checkout no longer qualifies for creation or replacement by the product.
        path = root / REGISTRY_RELATIVE_PATH
        path.parent.mkdir(exist_ok=True)
        path.write_text(registry_text([ONE]), encoding="utf-8")
        before = snapshot(root)
        with pytest.raises(ApprovalProofError):
            policy.write_working_keys([TWO])
        assert snapshot(root) == before
        return pid
    if case == "parent":
        _git(root.parent, "init", "-q")
        ApprovalProofService(root.parent).write_working_keys([ONE])
        fixture_head(root.parent)
        return pid
    path = policy.write_working_keys([ONE])
    if case in ("pending", "unreadable-history", "unknown-depth"):
        return pid
    if case == "index":
        _git(root, "add", "--", REGISTRY_RELATIVE_PATH)
        policy.write_working_keys([TWO])
        return pid
    if case == "damaged":
        path.write_bytes(b"{")
    if case == "ambiguous":
        policy.write_working_keys([ONE, TWO])
    if case in ("team", "team-pending"):
        pid = "SW-2099-044"
        child = root / pid
        child.mkdir()
        (child / ".copier-answers.yml").write_text(
            f"project_id: {pid}\nproject_name: Synthetic\nstack: python\nbusiness_line: SW\n",
            encoding="utf-8",
        )
        (root / REGISTRY).write_text(
            json.dumps(
                {
                    "schema_version": "workspace-registry.v1",
                    "projects": [{"project_id": pid, "project_root": pid, "development_root": pid}],
                }
            ),
            encoding="utf-8",
        )
        _git(root, "add", "--", REGISTRY.as_posix(), pid)
        _git(root, "commit", "-qm", "Synthetic team roster")
        if case == "team-pending":
            return pid
    fixture_head(root)
    if case == "missing":
        path.unlink()
        fixture_head(root)
        policy.write_working_keys([ONE])
    if case == "head":
        policy.write_working_keys([TWO])
        _git(root, "add", "--", REGISTRY_RELATIVE_PATH)
        policy.write_working_keys([ONE])
    return pid


@pytest.mark.parametrize(
    "case,state,expected",
    [
        ("new", "not_enabled", "本地未见生效"),
        ("pending", "suspended", "本地历史未见生效记录"),
        ("missing", "suspended", "当前 HEAD 缺失"),
        ("damaged", "suspended", "已提交登记损坏"),
        ("unreadable-history", "suspended", "历史无法核验"),
        ("shallow-empty", "suspended", "历史不完整或无法核验"),
        ("shallow-working", "suspended", "历史不完整或无法核验"),
        ("unknown-depth", "suspended", "历史不完整或无法核验"),
        ("index", "suspended", "暂存登记与工作区不一致"),
        ("head", "enforced", "仍按原 HEAD"),
        ("ready", "enforced", "已提交的批准登记有效"),
        ("ambiguous", "enforced", "无法唯一核实负责人"),
        ("parent", "suspended", "上级工程的审批规则"),
        ("team", "enforced", "团队受管工程"),
        ("team-pending", "suspended", "团队受管工程"),
    ],
)
def test_read_only_diagnosis(tmp_path, project, case, state, expected, monkeypatch):
    root, pid = project
    if case == "parent":
        # The personal application profile must be outside the parent repository.
        container = tmp_path / "enclosing"
        container.mkdir()
        root, pid = make_project(container, "nested")
    if case.startswith("shallow-"):
        # Force a real local shallow clone. Plain directory clones ignore --depth.
        _git(root, "commit", "--allow-empty", "-qm", "Synthetic second revision")
        target = tmp_path / case
        _git(tmp_path, "clone", "--no-local", "--depth=1", str(root), str(target))
        root = target
        assert (root / ".git" / "shallow").is_file()
        register_personal_workspace(root)
        (pid,) = WorkspaceContextService(str(root)).registered_project_ids()
    pid = _scenario(root, pid, case)
    ContinuityStore(root).initialize("2026-01-01T00:00:00Z", "fixture")
    if case in ("unreadable-history", "unknown-depth"):
        git = ApprovalProofService._git

        def deny_history(service, *args):
            if case == "unknown-depth" and "--is-shallow-repository" in args:
                raise OSError("synthetic-private-error")
            if (
                case == "unreadable-history"
                and "--reflog" in args
                and REGISTRY_RELATIVE_PATH in args
            ):
                return subprocess.CompletedProcess(args, 1, b"", b"synthetic-private-error")
            return git(service, *args)

        monkeypatch.setattr(ApprovalProofService, "_git", deny_history)

    def evidence():
        return snapshot(tmp_path), {
            p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_dir()
        }

    # The first AppContext in a process prepares empty user log directories. Account
    # for startup separately, then compare *all* directories and files around diagnostics.
    cold = evidence()
    AppContext(str(root))
    before = evidence()
    assert before[0] == cold[0]
    assert (
        cold[1] <= before[1] <= cold[1] | {Path("profile/.auto-pm"), Path("profile/.auto-pm/logs")}
    )

    def invoke(*args, code=0):
        result = CliRunner().invoke(cli, ["-w", str(root), *args], catch_exceptions=False)
        assert result.exit_code == code, result.output
        return result.stderr if code else result.stdout

    policy = ApprovalProofService(root)
    item = json.loads(invoke("pm", "approver-pin", "status", "--json"))
    assert item["state"] == state
    info = item["guidance"]
    assert expected in info and "营业状态" in info and "工单批准" in info
    if case.startswith("team") or case == "parent":
        assert "个人工程已登记" not in info
    else:
        assert "个人工程已登记" in info
    if state == "suspended":
        assert item["problem"] == info and "请先提交它" not in info
        with pytest.raises(ApprovalProofError):
            policy.committed_keys()
    if case in ("head", "ready"):
        assert policy.committed_studio_owner() == ONE
        assert item["approvers"] == [{"approver": ONE.approver, "key_id": ONE.key_id}]
    if case == "head":
        assert "暂存登记" in info and not item["working_tree_differs_from_committed"]
    if case == "ambiguous":
        with pytest.raises(ApprovalProofError):
            policy.committed_studio_owner()
    cockpit = PmCockpitService(root)
    assert info in cockpit.snapshot().notices
    gui = cockpit.snapshot(detailed_approval=False)
    if state == "suspended":
        assert any("审批暂不可用" in notice and "工单批准" in notice for notice in gui.notices)
        if case == "parent":
            assert info in gui.notices
    elif state == "enforced":
        assert any("已启用批准口令" in notice and "工单批准" in notice for notice in gui.notices)
    else:
        assert not any("审批暂不可用" in notice for notice in gui.notices)
    cmd = ("agent", "onboard", "--project-id", pid)
    report = invoke(*cmd, "--report")
    data = json.loads(invoke(*cmd, "--json"))
    proof = {
        "not_enabled": "LEGACY_CONFIRMATION",
        "enforced": "PIN_REQUIRED",
        "suspended": "BLOCKED",
    }[state]
    assert data["project"]["approval_readiness"] == proof
    assert info == next(c["summary"] for c in data["checks"] if c["id"] == "approval_proof")
    assert info in report.split("## §5 检查结果")[1].split("## §6 ")[0]
    section = report.split("## §10 规范与审批")[1].split("## §11 ")[0]
    assert f"审批准备状态 `{proof}`。登记依据与核对提示见 §5。具体任务仍须核对原审批。" in section
    if case in ("shallow-empty", "shallow-working", "unknown-depth", "unreadable-history"):
        dialog = studio_enrollment._registry(root)
        assert dialog["kind"] == "blocked" and not dialog["canEnroll"] and not dialog["ready"]
        assert dialog["message"] in info and expected in dialog["message"]
    unreadable = case in ("damaged", "shallow-empty", "shallow-working", "unknown-depth")
    assert info in invoke("pm", "approver-pin", "status", code=1 if unreadable else 0)
    for secret in (ONE.salt, ONE.verifier, TWO.salt, TWO.verifier, "synthetic-private-error"):
        assert secret not in report + str(item) + str(data) + str(gui.notices)
    assert evidence() == before


def test_periodic_snapshot_stays_lightweight_while_on_demand_diagnostics_remain_detailed(
    tmp_path, monkeypatch, isolated_profile, plain_synthetic_path
):
    """Background snapshots add only the mandatory source checks to the lightweight policy."""
    from auto_pm.application.core.daily_triage_service import DailyTriageService
    from auto_pm.ui.qml.bridges.pm_cockpit_bridge import _SnapshotWorker

    root = tmp_path / "unborn_git_project"
    root.mkdir()
    (root / ".copier-answers.yml").write_text(
        "project_id: SIM-204\nproject_name: Synthetic\nstack: python\n", encoding="utf-8"
    )
    _git(root, "init", "-q", "-b", "main")
    register_personal_workspace(root)
    (pid,) = WorkspaceContextService(str(root)).registered_project_ids()

    seen_git: list[tuple[str, ...]] = []
    real_git = ApprovalProofService._git

    def record_git(service, *args):
        seen_git.append(tuple(args))
        return real_git(service, *args)

    monkeypatch.setattr(ApprovalProofService, "_git", record_git)

    cockpit = PmCockpitService(root)
    worker = _SnapshotWorker(cockpit, DailyTriageService(root), pid, 1)
    worker.run()
    assert worker.done and worker.result is not None and not worker.error
    gui = worker.result
    assert not any("审批暂不可用" in notice for notice in gui.notices)
    # Three source checks must precede the original three lightweight probes.
    assert len(seen_git) == 6, seen_git
    assert [args[3] for args in seen_git[:3]] == ["rev-parse", "ls-files", "rev-list"]
    for args in seen_git[1:3]:
        assert args[-1] == ":(icase,literal).auto-pm-governance/approvers.json"
    assert not any(
        flag in args
        for args in seen_git[3:]
        for flag in ("symbolic-ref", "check-ref-format", "show-ref", "--is-shallow-repository", "ls-files")
    ), seen_git

    # Explicit on-demand diagnostics still produce the full detailed guidance.
    seen_git.clear()
    status = json.loads(
        CliRunner().invoke(cli, ["-w", str(root), "pm", "approver-pin", "status", "--json"]).stdout
    )
    assert status["state"] == "not_enabled"
    assert "本地未见生效" in status["guidance"] and "个人工程已登记" in status["guidance"]
    assert len(seen_git) > 6
    assert status["guidance"] in cockpit.snapshot().notices

    onboard = json.loads(
        CliRunner().invoke(cli, ["-w", str(root), "agent", "onboard", "--project-id", pid, "--json"]).stdout
    )
    assert onboard["project"]["approval_readiness"] == "LEGACY_CONFIRMATION"
    assert status["guidance"] == next(c["summary"] for c in onboard["checks"] if c["id"] == "approval_proof")
    dialog = studio_enrollment._registry(root)
    assert dialog["kind"] == "first" and dialog["canEnroll"] and not dialog["ready"]


def test_open_folder_refuses_switch_when_background_task_pending(tmp_path, isolated_profile):
    """Keep a real read in flight in its own Qt process without opening a window."""
    env, _ = _child_env(isolated_profile)
    script = r"""
import sys
from pathlib import Path
from threading import Event
from PySide6.QtCore import QCoreApplication
from auto_pm.infrastructure.personal_workspace import personal_state_root, register_personal_workspace
from auto_pm.ui.boss_qml_window import build_cockpit_bridge
from auto_pm.ui.personal_cockpit import PersonalCockpit

app = QCoreApplication([])
base = Path(sys.argv[1])
current, target = base / "current", base / "target"
current.mkdir()
target.mkdir()
register_personal_workspace(current)
cockpit = PersonalCockpit(base / "demo", lambda: None)
cockpit.workspace = current
cockpit.bridge = bridge = build_cockpit_bridge(str(current))
started, release = Event(), Event()
read = bridge._service.snapshot

def hold_read(**kwargs):
    started.set()
    assert release.wait(5)
    return read(**kwargs)

bridge._service.snapshot = hold_read
try:
    assert bridge.requestSnapshot()["accepted"] and started.wait(5)
    worker = bridge._snapshot_worker
    assert bridge.pending_tasks() == ("_SnapshotWorker",)
    try:
        cockpit.open_folder(target)
    except RuntimeError as exc:
        assert "当前工程正在处理任务" in str(exc)
    else:
        raise AssertionError("switch accepted during an active read")
    assert cockpit.workspace == current and cockpit.bridge is bridge
    assert personal_state_root(target) is None and QCoreApplication.instance() is app
finally:
    release.set()
    assert bridge.shutdown()
assert worker.done and worker.result is not None and not worker.error
"""
    subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(tmp_path)], env=env, check=True, timeout=90)


def test_readiness_diagnostics_disable_repository_fsmonitor(tmp_path, project):
    """Hostile repository-local core.fsmonitor must never execute during readiness checks."""
    root, pid = project
    _scenario(root, pid, "team")

    marker = tmp_path / "fsmonitor_ran.txt"
    payload = tmp_path / "fsmonitor_probe.py"
    payload.write_text(
        f"from pathlib import Path\nPath({marker.as_posix()!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    _git(root, "config", "core.fsmonitorHookVersion", "1")
    _git(root, "config", "core.fsmonitor", f'"{Path(sys.executable).as_posix()}" "{payload.as_posix()}"')

    service = ApprovalProofService(root)
    assert service.cockpit_readiness(detailed=True).status == "PIN_REQUIRED"
    assert service.cockpit_readiness(detailed=False).status == "PIN_REQUIRED"
    assert PmCockpitService(root).snapshot().notices
    cli_result = CliRunner().invoke(cli, ["-w", str(root), "pm", "approver-pin", "status", "--json"], catch_exceptions=False)
    assert cli_result.exit_code == 0, cli_result.output
    assert json.loads(cli_result.stdout)["state"] == "enforced"
    assert not marker.exists()

    # Confirm the armed repository probe really fires when Git runs without the override.
    subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, check=False, timeout=15)
    assert marker.exists()
