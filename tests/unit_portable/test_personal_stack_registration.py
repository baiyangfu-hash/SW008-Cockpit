"""WBS-15 Wave 3A acceptance tests: explicit personal stack registration (CLI + GUI + context)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.first_claim import claim_role, project_claim_role
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_intake_service import PmIntakeService
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.execution_adapter import ExecutionRole
from auto_pm.infrastructure.personal_workspace import (
    CONTROLLED_PERSONAL_STACKS,
    PersonalWorkspaceError,
    business_type_registration_path,
    detach_personal_root,
    personal_state_root,
    read_personal_stack,
    register_personal_business_type,
    register_personal_stack,
    register_personal_workspace,
    stack_registration_path,
)
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setattr(Path, "home", lambda: profile)
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
    ):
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

    placeholders = {
        parent / ".git"
        for parent in tmp_path.parents
        if (parent / ".git").is_dir() and not any((parent / ".git").iterdir())
    }
    if placeholders:
        normal_stat = Path.stat
        normal_lstat = os.lstat

        def stat_without_placeholders(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path in placeholders:
                raise FileNotFoundError(2, "synthetic guard mount excluded")
            return normal_stat(path, follow_symlinks=follow_symlinks)

        def lstat_without_placeholders(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if not isinstance(path, int) and Path(os.fsdecode(path)) in placeholders:  # type: ignore[arg-type]
                raise FileNotFoundError(2, "synthetic guard mount excluded")
            return normal_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "stat", stat_without_placeholders)
        monkeypatch.setattr(os, "lstat", lstat_without_placeholders)

    return tmp_path


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    proc = subprocess.run(
        ["git", "-c", "core.longpaths=true", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return proc.stdout.strip()


def _snapshot_tree(repo: Path) -> dict[Path, tuple[bytes, int]]:
    return {
        p.relative_to(repo): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def _init_ordinary_git_repo(repo: Path) -> dict[Path, tuple[bytes, int]]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")
    (repo / "README.md").write_text("# Ordinary Existing Repo\n", encoding="utf-8", newline="\n")
    src = repo / "src"
    src.mkdir()
    (src / "app.py").write_text("def main() -> int:\n    return 0\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Initial synthetic commit")
    return _snapshot_tree(repo)


def test_t1_ordinary_repo_stays_unknown_and_blocked_before_confirmation(isolated_env: Path) -> None:
    repo = isolated_env / "plain_git_repo"
    before = _init_ordinary_git_repo(repo)
    runner = CliRunner()

    opened = runner.invoke(cli, ["-w", str(repo), "studio", "open"], catch_exceptions=False)
    assert opened.exit_code == 0, opened.output
    open_payload = json.loads(opened.output)
    pid = open_payload["project_id"]
    assert open_payload["stack"] == ""

    ctx = WorkspaceContextService(str(repo)).resolve(project_id=pid, start_path=repo)
    assert ctx.subject.source == "personal-workspace"
    assert ctx.subject.stack == "unknown"
    assert ctx.subject.business_type == ""

    role_id, role_reason = claim_role(ctx.subject.stack, ctx.subject.business_type)
    assert role_id == ""
    assert "unknown" in role_reason
    assert project_claim_role(repo, pid)[0] == ""
    assert PmIntakeService.domain_for_stack("unknown") is None

    onboard = AgentOnboardService(repo).onboard(project_id=pid)
    assert onboard["project"]["stack"] == "unknown"
    assert onboard["role"]["stack_execution_role"] == "unresolved"
    assert _snapshot_tree(repo) == before
    assert not list(repo.glob("PM_SESSION_*.md"))


def test_t2_explicit_stack_confirmation_cli_evidence_and_zero_repo_mutation(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CONTROLLED_PERSONAL_STACKS == frozenset({"python", "plc"})
    runner = CliRunner()

    # T2a: studio open followed by studio register-stack --stack python
    py_repo = isolated_env / "ordinary_python_repo"
    before_py = _init_ordinary_git_repo(py_repo)
    opened = runner.invoke(cli, ["-w", str(py_repo), "studio", "open"], catch_exceptions=False)
    assert opened.exit_code == 0, opened.output
    open_payload = json.loads(opened.output)
    pid_py = open_payload["project_id"]
    slot_py = Path(open_payload["personal_state_root"])

    ctx_before = WorkspaceContextService(str(py_repo)).resolve(project_id=pid_py, start_path=py_repo)
    assert ctx_before.subject.stack == "unknown"

    # Agent sessions cannot invoke studio register-stack or studio open --stack.
    with monkeypatch.context() as agent_ctx:
        agent_ctx.setenv("CODEX_THREAD_ID", "synthetic-agent-thread")
        denied = runner.invoke(cli, ["-w", str(py_repo), "studio", "register-stack", "--stack", "python"])
        assert denied.exit_code != 0
        assert read_personal_stack(slot_py) == ""

    reg = runner.invoke(
        cli, ["-w", str(py_repo), "studio", "register-stack", "--stack", "python"], catch_exceptions=False
    )
    assert reg.exit_code == 0, reg.output
    reg_payload = json.loads(reg.output)
    assert reg_payload == {
        "schema_version": "studio-stack.v1",
        "workspace_root": str(py_repo.resolve()),
        "project_id": pid_py,
        "stack": "python",
        "approval_granted": False,
        "workspace_mutated": False,
    }

    stack_file = stack_registration_path(slot_py)
    assert stack_file.is_file()
    stack_sha = hashlib.sha256(stack_file.read_bytes()).hexdigest()

    ctx_after = WorkspaceContextService(str(py_repo)).resolve(project_id=pid_py, start_path=py_repo)
    assert ctx_after.subject.stack == "python"
    assert ctx_after.evidence_id != ctx_before.evidence_id
    assert any(entry.path == str(stack_file) and entry.sha256 == stack_sha for entry in ctx_after.read_set)

    assert claim_role(ctx_after.subject.stack, ctx_after.subject.business_type) == (
        ExecutionRole.FULLSTACK_ENGINEER.value,
        "",
    )
    assert project_claim_role(py_repo, pid_py) == (ExecutionRole.FULLSTACK_ENGINEER.value, "")
    assert PmIntakeService.domain_for_stack(ctx_after.subject.stack) == "SCPT"

    onboard_py = AgentOnboardService(py_repo).onboard(project_id=pid_py)
    assert onboard_py["project"]["stack"] == "python"
    assert onboard_py["role"]["stack_execution_role"] == ExecutionRole.FULLSTACK_ENGINEER.value
    assert _snapshot_tree(py_repo) == before_py
    assert not _git(py_repo, "status", "--porcelain=v1", "--untracked-files=all")
    assert not list(py_repo.glob("PM_SESSION_*.md"))

    # T2b: studio open --stack plc directly
    plc_repo = isolated_env / "ordinary_plc_repo"
    before_plc = _init_ordinary_git_repo(plc_repo)
    opened_plc = runner.invoke(
        cli, ["-w", str(plc_repo), "studio", "open", "--stack", "plc"], catch_exceptions=False
    )
    assert opened_plc.exit_code == 0, opened_plc.output
    plc_payload = json.loads(opened_plc.output)
    assert plc_payload["stack"] == "plc"
    pid_plc = plc_payload["project_id"]

    ctx_plc = WorkspaceContextService(str(plc_repo)).resolve(project_id=pid_plc, start_path=plc_repo)
    assert ctx_plc.subject.stack == "plc"
    assert project_claim_role(plc_repo, pid_plc) == (ExecutionRole.PLC_ELECTRICAL_ENGINEER.value, "")
    assert PmIntakeService.domain_for_stack(ctx_plc.subject.stack) == "PLC"
    assert _snapshot_tree(plc_repo) == before_plc
    assert not list(plc_repo.glob("PM_SESSION_*.md"))


def test_t3_idempotent_confirm_and_fail_closed_on_overwrite_or_invalid_stack(isolated_env: Path) -> None:
    repo = isolated_env / "idempotent_repo"
    _init_ordinary_git_repo(repo)
    runner = CliRunner()

    # Invalid values before binding leave no slot.
    for bad in ("unknown", "", "rust"):
        bad_open = runner.invoke(cli, ["-w", str(repo), "studio", "open", "--stack", bad])
        assert bad_open.exit_code != 0
        assert personal_state_root(repo) is None
        with pytest.raises(PersonalWorkspaceError):
            register_personal_workspace(repo, stack=bad)
        assert personal_state_root(repo) is None

    open_res = runner.invoke(
        cli, ["-w", str(repo), "studio", "open", "--stack", "python"], catch_exceptions=False
    )
    assert open_res.exit_code == 0, open_res.output
    slot = Path(json.loads(open_res.output)["personal_state_root"])
    stack_file = stack_registration_path(slot)
    original_bytes = stack_file.read_bytes()

    # Same value (including case normalization) is idempotent.
    repeat_cli = runner.invoke(
        cli, ["-w", str(repo), "studio", "register-stack", "--stack", "PYTHON"], catch_exceptions=False
    )
    assert repeat_cli.exit_code == 0, repeat_cli.output
    assert json.loads(repeat_cli.output)["stack"] == "python"
    assert register_personal_stack(repo, "python") == "python"
    assert stack_file.read_bytes() == original_bytes

    # Overwrite with a different stack or invalid value fails closed without mutating the record.
    overwrite_cli = runner.invoke(cli, ["-w", str(repo), "studio", "register-stack", "--stack", "plc"])
    assert overwrite_cli.exit_code != 0 and "不能直接覆盖" in overwrite_cli.output
    assert stack_file.read_bytes() == original_bytes

    for bad in ("unknown", "", "rust"):
        bad_cli = runner.invoke(cli, ["-w", str(repo), "studio", "register-stack", "--stack", bad])
        assert bad_cli.exit_code != 0
        with pytest.raises(PersonalWorkspaceError):
            register_personal_stack(repo, bad)
        assert stack_file.read_bytes() == original_bytes


def test_t4_bidirectional_conflicts_with_business_type_and_directory_anchors(isolated_env: Path) -> None:
    runner = CliRunner()

    # 1. Mutual exclusion in studio open
    repo_both = isolated_env / "both_flags_repo"
    _init_ordinary_git_repo(repo_both)
    both_cli = runner.invoke(
        cli, ["-w", str(repo_both), "studio", "open", "--business-type", "spec_center", "--stack", "python"]
    )
    assert both_cli.exit_code != 0
    assert personal_state_root(repo_both) is None
    with pytest.raises(PersonalWorkspaceError, match="互斥"):
        register_personal_workspace(repo_both, business_type="spec_center", stack="python")

    # 2. spec_center already registered -> register-stack refused
    repo_spec = isolated_env / "spec_then_stack"
    _init_ordinary_git_repo(repo_spec)
    assert runner.invoke(cli, ["-w", str(repo_spec), "studio", "open", "--business-type", "spec_center"]).exit_code == 0
    deny_stack = runner.invoke(cli, ["-w", str(repo_spec), "studio", "register-stack", "--stack", "python"])
    assert deny_stack.exit_code != 0 and "受控业务类型" in deny_stack.output

    # 3. stack already registered -> register-type refused
    repo_stack = isolated_env / "stack_then_spec"
    _init_ordinary_git_repo(repo_stack)
    open_stack = runner.invoke(cli, ["-w", str(repo_stack), "studio", "open", "--stack", "python"])
    assert open_stack.exit_code == 0
    slot_stack = Path(json.loads(open_stack.output)["personal_state_root"])
    pid_stack = json.loads(open_stack.output)["project_id"]
    deny_type = runner.invoke(cli, ["-w", str(repo_stack), "studio", "register-type", "--type", "spec_center"])
    assert deny_type.exit_code != 0 and "已确认技术栈" in deny_type.output
    with pytest.raises(PersonalWorkspaceError, match="已确认技术栈"):
        register_personal_business_type(repo_stack, "spec_center")

    # 4. Hand-injected dual registration fails closed in WorkspaceContextService.resolve()
    btype_file = business_type_registration_path(slot_stack)
    btype_file.parent.mkdir(mode=0o700, exist_ok=True)
    btype_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "studio": slot_stack.name,
                "project_id": pid_stack,
                "business_type": "spec_center",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceContextError, match="互斥冲突"):
        WorkspaceContextService(str(repo_stack)).resolve(project_id=pid_stack, start_path=repo_stack)

    # 5. Directory anchor .plc.json -> confirming python fails closed on write and readback
    plc_anchor_repo = isolated_env / "plc_anchor_repo"
    _init_ordinary_git_repo(plc_anchor_repo)
    (plc_anchor_repo / ".plc.json").write_text(json.dumps({"name": "LinePLC"}), encoding="utf-8")
    _git(plc_anchor_repo, "add", ".plc.json")
    _git(plc_anchor_repo, "commit", "-qm", "add plc anchor")

    deny_open_mismatch = runner.invoke(cli, ["-w", str(plc_anchor_repo), "studio", "open", "--stack", "python"])
    assert deny_open_mismatch.exit_code != 0 and "冲突" in deny_open_mismatch.output
    assert personal_state_root(plc_anchor_repo) is None

    slot_plc = register_personal_workspace(plc_anchor_repo)
    pid_plc = f"LOCAL-{slot_plc.name[:16].upper()}"
    deny_reg_mismatch = runner.invoke(
        cli, ["-w", str(plc_anchor_repo), "studio", "register-stack", "--stack", "python"]
    )
    assert deny_reg_mismatch.exit_code != 0 and "冲突" in deny_reg_mismatch.output
    assert read_personal_stack(slot_plc) == ""

    # Hand-inject conflicting stack/registration.json -> resolve() must fail closed.
    s_file = stack_registration_path(slot_plc)
    s_file.parent.mkdir(mode=0o700, exist_ok=True)
    s_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "studio": slot_plc.name,
                "project_id": pid_plc,
                "stack": "python",
                "confirmed_at_utc": "2027-01-02T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceContextError, match="冲突"):
        WorkspaceContextService(str(plc_anchor_repo)).resolve(project_id=pid_plc, start_path=plc_anchor_repo)


def test_t5_team_workspace_unbound_and_detached_directory_guards(isolated_env: Path) -> None:
    runner = CliRunner()

    # 1. Unbound ordinary folder
    unbound = isolated_env / "unbound_repo"
    _init_ordinary_git_repo(unbound)
    res_unbound = runner.invoke(cli, ["-w", str(unbound), "studio", "register-stack", "--stack", "python"])
    assert res_unbound.exit_code != 0 and "显式打开并绑定" in res_unbound.output
    assert personal_state_root(unbound) is None

    # 2. Team-governed workspace with workspace_registry.json
    team_repo = isolated_env / "team_repo"
    _init_ordinary_git_repo(team_repo)
    reg_file = team_repo / REGISTRY
    reg_file.parent.mkdir(parents=True)
    reg_file.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": "SW-2099-901", "project_root": ".", "development_root": "."}],
            }
        ),
        encoding="utf-8",
    )
    _git(team_repo, "add", ".")
    _git(team_repo, "commit", "-qm", "team registry")

    team_open = runner.invoke(cli, ["-w", str(team_repo), "studio", "open", "--stack", "python"])
    assert team_open.exit_code != 0 and "团队受管工作空间" in team_open.output
    team_reg = runner.invoke(cli, ["-w", str(team_repo), "studio", "register-stack", "--stack", "python"])
    assert team_reg.exit_code != 0 and "团队受管工作空间" in team_reg.output
    with pytest.raises(PersonalWorkspaceError, match="团队受管工作空间"):
        register_personal_stack(team_repo, "python")

    # 3. Detached personal slot
    detached_repo = isolated_env / "detached_repo"
    _init_ordinary_git_repo(detached_repo)
    slot = register_personal_workspace(detached_repo)
    detach_personal_root(detached_repo, slot)
    with pytest.raises(PersonalWorkspaceError, match="解除接管"):
        register_personal_stack(detached_repo, "python")


def test_t6_corrupted_tampered_and_symlinked_stack_registration_fails_closed(isolated_env: Path) -> None:
    repo = isolated_env / "tamper_repo"
    _init_ordinary_git_repo(repo)
    slot = register_personal_workspace(repo)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    register_personal_stack(repo, "python")
    stack_file = stack_registration_path(slot)
    valid_payload = json.loads(stack_file.read_text(encoding="utf-8"))

    # Corrupt JSON & schema / identity tampering cases
    bad_payloads = [
        "{corrupted-json",
        json.dumps([1, 2, 3]),
        json.dumps({**valid_payload, "schema": 2}),
        json.dumps({**valid_payload, "schema": True}),
        json.dumps({**valid_payload, "studio": "0" * 24}),
        json.dumps({**valid_payload, "project_id": "LOCAL-0000000000000000"}),
        json.dumps({**valid_payload, "stack": "unknown"}),
        json.dumps({**valid_payload, "confirmed_at_utc": "2027-01-02T12:00:00"}),  # naive
        json.dumps({**valid_payload, "confirmed_at_utc": "not-a-timestamp"}),
        json.dumps({**valid_payload, "extra": "unexpected"}),
    ]
    for raw in bad_payloads:
        stack_file.write_text(raw, encoding="utf-8")
        with pytest.raises(PersonalWorkspaceError, match="技术栈登记无效"):
            read_personal_stack(slot)
        with pytest.raises(PersonalWorkspaceError, match="技术栈登记无效"):
            register_personal_stack(repo, "python")
        with pytest.raises(WorkspaceContextError, match="技术栈登记无效"):
            WorkspaceContextService(str(repo)).resolve(project_id=pid, start_path=repo)

    # Symlink replacement on stack/registration.json must fail closed.
    decoy = isolated_env / "decoy_stack.json"
    decoy.write_text(json.dumps(valid_payload), encoding="utf-8")
    stack_file.unlink()
    try:
        stack_file.symlink_to(decoy)
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this platform")
    with pytest.raises(PersonalWorkspaceError, match="技术栈登记无效"):
        read_personal_stack(slot)
    with pytest.raises(WorkspaceContextError, match="技术栈登记无效"):
        WorkspaceContextService(str(repo)).resolve(project_id=pid, start_path=repo)


def test_t7_static_qml_and_readonly_onboarding_wizard_guards() -> None:
    root = Path(auto_pm.__file__).resolve().parent
    wizard_py = (root / "ui" / "onboarding_wizard.py").read_text(encoding="utf-8")
    card_qml = (root / "ui" / "qml" / "components" / "OnboardingWizardCard.qml").read_text(
        encoding="utf-8"
    )

    assert "register_personal_stack" not in wizard_py
    assert "PM_SESSION" not in card_qml
    assert 'objectName: "onboardingStackStatus"' in card_qml
    assert 'objectName: "personalStackConfirmBox"' in card_qml
    assert 'objectName: "confirmPersonalStackPythonButton"' in card_qml
    assert 'objectName: "confirmPersonalStackPlcButton"' in card_qml
    assert 'objectName: "personalStackConfirmFeedback"' in card_qml
    assert "readOnly: true" in card_qml


_QT_T7_CHILD = r"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from auto_pm.application.core.github_integration import save_github_enabled
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.infrastructure.personal_workspace import (
    read_personal_stack,
    register_personal_workspace,
)
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit

workdir = Path(sys.argv[1])
for marker in (*AGENT_MARKERS, "AUTO_PM_AGENT", "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
    os.environ.pop(marker, None)

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
QQuickStyle.setStyle("Basic")


def git(folder: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    subprocess.run(["git", "-C", str(folder), *args], check=True, env=env, capture_output=True)


def dir_digest(folder: Path) -> dict[str, str]:
    result = {}
    for path in sorted(folder.rglob("*")):
        rel = str(path.relative_to(folder))
        if path.is_file():
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        elif path.is_dir():
            result[f"{rel}/"] = "dir"
    return result


def luminance(color_val) -> float:
    c = QColor(color_val)
    return 0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()


def settle_cockpit(session: PersonalCockpit, expected_stack: str = "") -> None:
    idle_ticks = 0
    for _ in range(150):
        app.processEvents()
        win = session.engine.rootObjects()[0]
        card = win.findChild(QObject, "onboardingWizardCard")
        stack_chip = win.findChild(QObject, "onboardingStackStatus")
        busy = bool(session.bridge and session.bridge.pending_tasks())
        has_project = bool(win.property("currentProjectId"))
        has_summary = bool(card and card.property("hasSummary"))
        chip_text = str(stack_chip.property("labelText") or "") if stack_chip else ""
        stack_ok = (not expected_stack) or (chip_text == f"技术栈：{expected_stack}")
        if not busy and has_project and has_summary and stack_ok:
            idle_ticks += 1
            if idle_ticks >= 3:
                return
        else:
            idle_ticks = 0
        QTimer.singleShot(30, app.quit)
        app.exec()
    raise AssertionError(f"Timed out waiting for cockpit summary stack={expected_stack!r}")


def find_visible_item(root_item, name: str):
    hits = []

    def visit(item):
        if item.objectName() == name and item.isVisible() and item.width() > 0:
            hits.append(item)
        for child in item.childItems():
            visit(child)

    visit(root_item)
    return hits[0] if hits else None


# 1. Ordinary unknown-stack repo
proj = workdir / "gui-unknown-stack"
proj.mkdir(parents=True)
(proj / "README.md").write_text("# Unknown GUI Repo\n", encoding="utf-8")
git(proj, "init", "-q", "-b", "main")
git(proj, "add", ".")
git(proj, "commit", "-qm", "init")
slot = register_personal_workspace(proj)
save_github_enabled(proj, False)

before_proj = dir_digest(proj)

session = PersonalCockpit(workdir / "demo", lambda: None)
session.open_folder(proj, restore=True)
try:
    settle_cockpit(session, expected_stack="unknown")
    win = session.engine.rootObjects()[0]
    card = win.findChild(QObject, "onboardingWizardCard")
    stack_chip = win.findChild(QObject, "onboardingStackStatus")
    confirm_box = win.findChild(QObject, "personalStackConfirmBox")
    prompt = win.findChild(QObject, "personalStackConfirmPrompt")
    btn_py = win.findChild(QObject, "confirmPersonalStackPythonButton")
    btn_plc = win.findChild(QObject, "confirmPersonalStackPlcButton")
    feedback = win.findChild(QObject, "personalStackConfirmFeedback")

    assert card and bool(card.property("canConfirmPersonalStack")) is True
    assert confirm_box and bool(confirm_box.property("visible")) is True
    assert stack_chip and str(stack_chip.property("labelText")) == "技术栈：unknown"
    assert btn_py and bool(btn_py.property("enabled")) is True
    assert btn_plc and bool(btn_plc.property("enabled")) is True
    assert not (slot / "stack").exists()
    assert read_personal_stack(slot) == ""
    assert dir_digest(proj) == before_proj

    prompt_luma = round(luminance(prompt.property("color")), 1)
    box_luma = round(luminance(confirm_box.property("color")), 1)
    btn_py_text_luma = round(luminance(btn_py.property("contentItem").property("color")), 1)

    # Click the visible Python confirmation button inside the QML window.
    clickable_py = find_visible_item(win.contentItem(), "confirmPersonalStackPythonButton")
    assert clickable_py is not None
    pt = clickable_py.mapToScene(clickable_py.boundingRect().center())
    QTest.mouseClick(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(int(pt.x()), int(pt.y())))

    settle_cockpit(session, expected_stack="python")
    QTimer.singleShot(60, app.quit)
    app.exec()

    confirmed_stack = read_personal_stack(slot)
    after_chip_text = str(stack_chip.property("labelText"))
    after_can_confirm = bool(card.property("canConfirmPersonalStack"))
    feedback_text = str(feedback.property("text") or "")
    feedback_luma = round(luminance(feedback.property("color")), 1)
    feedback_bg_luma = round(luminance(confirm_box.property("color")), 1)
    proj_unchanged = dir_digest(proj) == before_proj
finally:
    if session.engine is not None and session.bridge is not None:
        shutdown_cockpit(session.engine, session.bridge)

# 2. spec_center repo must NOT expose stack confirmation buttons.
spec_proj = workdir / "gui-spec-center"
spec_proj.mkdir(parents=True)
(spec_proj / "README.md").write_text("# Spec Center\n", encoding="utf-8")
git(spec_proj, "init", "-q", "-b", "main")
git(spec_proj, "add", ".")
git(spec_proj, "commit", "-qm", "init spec")
register_personal_workspace(spec_proj, business_type="spec_center")
save_github_enabled(spec_proj, False)

session_spec = PersonalCockpit(workdir / "demo", lambda: None)
session_spec.open_folder(spec_proj, restore=True)
try:
    settle_cockpit(session_spec, expected_stack="unknown")
    win_spec = session_spec.engine.rootObjects()[0]
    card_spec = win_spec.findChild(QObject, "onboardingWizardCard")
    spec_can_confirm = bool(card_spec.property("canConfirmPersonalStack"))
finally:
    if session_spec.engine is not None and session_spec.bridge is not None:
        shutdown_cockpit(session_spec.engine, session_spec.bridge)

print(
    "WBS15_STACK_QT:"
    + json.dumps(
        {
            "confirmedStack": confirmed_stack,
            "afterChipText": after_chip_text,
            "afterCanConfirm": after_can_confirm,
            "feedbackText": feedback_text,
            "promptLuma": prompt_luma,
            "boxLuma": box_luma,
            "btnPyTextLuma": btn_py_text_luma,
            "feedbackLuma": feedback_luma,
            "feedbackBgLuma": feedback_bg_luma,
            "projUnchanged": proj_unchanged,
            "specCanConfirm": spec_can_confirm,
        },
        ensure_ascii=False,
    )
)
"""


def test_t7_offscreen_qt_explicit_stack_confirmation_and_dark_readability(tmp_path: Path) -> None:
    pytest.importorskip("PySide6")
    profile = tmp_path / "profile"
    workdir = tmp_path / "work"
    profile.mkdir()
    workdir.mkdir()
    repo_root = Path(auto_pm.__file__).resolve().parent.parent
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_", "GEMINI_"))
    }
    env.update(
        HOME=str(profile),
        USERPROFILE=str(profile),
        APPDATA=str(profile),
        LOCALAPPDATA=str(profile),
        XDG_CONFIG_HOME=str(profile),
        XDG_DATA_HOME=str(profile),
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
        PYTHONIOENCODING="utf-8",
        PYTHONPATH=str(repo_root),
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _QT_T7_CHILD, str(workdir)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"Qt child failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("WBS15_STACK_QT:"):
            payload = json.loads(line[len("WBS15_STACK_QT:") :])
            break
    assert payload is not None, f"Missing WBS15_STACK_QT payload:\n{proc.stdout}"
    assert payload["confirmedStack"] == "python"
    assert payload["afterChipText"] == "技术栈：python"
    assert payload["afterCanConfirm"] is False
    assert "python" in payload["feedbackText"]
    assert payload["projUnchanged"] is True
    assert payload["specCanConfirm"] is False
    assert payload["promptLuma"] > 180.0 and payload["boxLuma"] < 60.0
    assert payload["btnPyTextLuma"] > 200.0
    assert payload["feedbackLuma"] > 200.0 and payload["feedbackBgLuma"] < 60.0
