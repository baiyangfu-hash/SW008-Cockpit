"""WBS-13 acceptance tests: controlled business types starting with spec_center (规范中心)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

import auto_pm.application.core.role_pack_service as role_pack_module
import auto_pm.infrastructure.personal_workspace as personal
from auto_pm.application.core.agent_desk import AgentDeskService
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskAccessError, DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeService
from auto_pm.application.core.project_specification import (
    inspect_project_specifications,
    scope_spec_domains,
)
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.business_type import CONTROLLED_BUSINESS_TYPES, business_type_label
from auto_pm.contracts.execution_adapter import ExecutionRole, execution_role_for_stack
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.desk_store import DeskStore
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    business_type_registration_path,
    personal_state_root,
    register_personal_business_type,
    register_personal_workspace,
)
from auto_pm.ui.cli.__main__ import cli

PIN = "spec-center-owner-pin-2099"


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

    # Exclude any synthetic guard empty `.git` dirs above tmp_path in hosted sandboxes.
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

        def lstat_without_placeholders(path, *args, **kwargs):
            if not isinstance(path, int) and Path(os.fsdecode(path)) in placeholders:
                raise FileNotFoundError(2, "synthetic guard mount excluded")
            return normal_lstat(path, *args, **kwargs)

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


def _init_doc_repo(repo: Path, *, with_approver: bool = True) -> dict[Path, bytes]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")
    (repo / ".gitignore").write_text(".auto-pm/\n", encoding="utf-8")
    docs = repo / "docs"
    docs.mkdir()
    (docs / "LSP-001.md").write_text("# 规范条文 001\n\n初始规则。\n", encoding="utf-8", newline="\n")
    (docs / "README.md").write_text("# 规范中心说明\n\n仅供说明。\n", encoding="utf-8", newline="\n")
    if with_approver:
        ApprovalProofService(repo).write_working_keys([make_key("Owner", PIN, n=1024)])
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Synthetic plain document workspace")
    return {
        p.relative_to(repo): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def _bind_spec_only_vault(tmp_path: Path) -> tuple[Path, str]:
    library = tmp_path / "spec_center_vault"
    library.mkdir(parents=True, exist_ok=True)
    spec_text = "---\nspec_id: SPEC-001\nversion: '1.0.0'\n---\n规范中心受控法典条款。\n"
    (library / "SPEC-001.md").write_text(spec_text, encoding="utf-8", newline="\n")
    (library / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    "SPEC-001": {
                        "domain": "spec",
                        "lifecycle": "stable",
                        "version": "1.0.0",
                        "canonical_path": "SPEC-001.md",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    bind_spec_vault(library)
    return library, spec_text


def test_spec_center_registration_persists_across_reopen_without_side_effects(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = isolated_env / "plain_docs_repo"
    before_files = _init_doc_repo(repo)
    runner = CliRunner()

    # Unknown / preset-free types never loosen spec/domain/role controls.
    assert tuple(CONTROLLED_BUSINESS_TYPES) == ("spec_center",)
    assert business_type_label("spec_center") == "规范中心"
    assert scope_spec_domains("unknown") == frozenset({"python", "plc"})
    assert PmIntakeService.domain_for_stack("unknown") is None
    assert PmIntakeService.domain_for_stack("custom_other") is None
    with pytest.raises(ValueError, match="未登记的执行技术栈"):
        execution_role_for_stack("unknown")
    with pytest.raises(ValueError, match="未登记的执行技术栈"):
        execution_role_for_stack("custom_other")

    # Unknown type refusal on explicit registration CLI.
    bad_open = runner.invoke(
        cli, ["-w", str(repo), "studio", "open", "--business-type", "custom_other"]
    )
    assert bad_open.exit_code != 0
    bad_reg = runner.invoke(cli, ["-w", str(repo), "studio", "register-type", "--type", "custom_other"])
    assert bad_reg.exit_code != 0 and "未知类型不会自动放宽" in bad_reg.output
    assert personal_state_root(repo) is None

    # Agent sessions cannot open or register business types.
    with monkeypatch.context() as agent_ctx:
        agent_ctx.setenv("CODEX_THREAD_ID", "synthetic-agent-thread")
        agent_open = runner.invoke(
            cli, ["-w", str(repo), "studio", "open", "--business-type", "spec_center"]
        )
        assert agent_open.exit_code != 0

    # Preset PLC / Python projects cannot disguise themselves as spec_center.
    py_repo = isolated_env / "python_preset_repo"
    py_repo.mkdir()
    _git(py_repo, "init", "-q", "-b", "main")
    (py_repo / ".copier-answers.yml").write_text(
        json.dumps(
            {
                "project_id": "SW-2099-701",
                "project_name": "PresetPy",
                "stack": "python",
                "business_line": "SW",
            }
        ),
        encoding="utf-8",
    )
    _git(py_repo, "add", ".")
    _git(py_repo, "-c", "user.name=S", "-c", "user.email=s@e.invalid", "commit", "-qm", "preset")
    disguise = runner.invoke(
        cli, ["-w", str(py_repo), "studio", "open", "--business-type", "spec_center"]
    )
    assert disguise.exit_code != 0 and "不能登记为受控业务类型" in disguise.output

    # Explicit owner open & registration of spec_center keeps checkout untouched and grants no approvals/snapshots.
    opened = runner.invoke(
        cli, ["-w", str(repo), "studio", "open", "--business-type", "spec_center"], catch_exceptions=False
    )
    assert opened.exit_code == 0, opened.output
    first_payload = json.loads(opened.output)
    assert first_payload["business_type"] == "spec_center"
    assert first_payload["business_type_label"] == "规范中心"
    pid = first_payload["project_id"]
    slot = Path(first_payload["personal_state_root"])
    assert pid.startswith("LOCAL-")
    assert personal_state_root(repo) == slot
    assert not _git(repo, "status", "--porcelain=v1", "--untracked-files=all")
    after_files = {
        p.relative_to(repo): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }
    assert after_files == before_files
    assert not ContinuityStore(repo).db_path.exists()
    assert planning_changes(repo).list_all_changes() == []

    # Idempotent reopen preserves exact project_id, slot, and spec_center semantics.
    reopened = runner.invoke(cli, ["-w", str(repo), "studio", "open"], catch_exceptions=False)
    assert reopened.exit_code == 0, reopened.output
    reopen_payload = json.loads(reopened.output)
    assert reopen_payload["project_id"] == pid
    assert reopen_payload["personal_state_root"] == str(slot)
    assert reopen_payload["business_type"] == "spec_center"
    assert reopen_payload["business_type_label"] == "规范中心"

    reg_cmd = runner.invoke(
        cli, ["-w", str(repo), "studio", "register-type", "--type", "spec_center"], catch_exceptions=False
    )
    assert reg_cmd.exit_code == 0, reg_cmd.output
    reg_payload = json.loads(reg_cmd.output)
    assert reg_payload["approval_granted"] is False
    assert reg_payload["snapshot_published"] is False

    ctx = WorkspaceContextService(str(repo)).resolve(project_id=pid, start_path=repo)
    assert ctx.subject_project_id == pid
    assert ctx.subject.stack == "unknown"
    assert ctx.subject.business_type == "spec_center"
    assert scope_spec_domains("spec_center") == frozenset({"python", "plc"})
    assert PmIntakeService.domain_for_stack("spec_center") is None
    with pytest.raises(ValueError, match="未登记的执行技术栈"):
        execution_role_for_stack("spec_center")
    assert scope_spec_domains(ctx.subject.stack, business_type=ctx.subject.business_type) == frozenset({"spec"})
    assert PmIntakeService.domain_for_stack(ctx.subject.stack, business_type=ctx.subject.business_type) == "SPEC"
    assert execution_role_for_stack(ctx.subject.stack, business_type=ctx.subject.business_type) == ExecutionRole.SPEC_GOVERNANCE


def test_spec_center_authorization_scoped_delivery_and_onboard_readback(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = isolated_env / "spec_center_docs"
    _init_doc_repo(repo)
    _library, expected_spec_text = _bind_spec_only_vault(isolated_env)
    runner = CliRunner()

    open_res = runner.invoke(
        cli, ["-w", str(repo), "studio", "open", "--business-type", "spec_center"], catch_exceptions=False
    )
    assert open_res.exit_code == 0, open_res.output
    pid = json.loads(open_res.output)["project_id"]

    # spec_center only binds 'spec' specs and stays independent of PLC/Python libraries.
    subject = WorkspaceContextService(str(repo)).resolve(project_id=pid, start_path=repo).subject
    spec_report = inspect_project_specifications(
        repo, scope_spec_domains(subject.stack, business_type=subject.business_type)
    )
    assert spec_report["verification"] == "verified"
    assert [item["spec_id"] for item in spec_report["applicable"]] == ["SPEC-001"]

    store = ContinuityStore(repo)
    store.initialize("2026-12-15T00:00:00Z", "fixture")
    AgentRegistryService(repo).register("gemini")
    cred_file = isolated_env / "gemini.key"
    DeskCredentialStore(repo).issue_to_file("gemini", pin=PIN, destination=cred_file)

    request_id = "REQ-SPEC-CENTER-001"
    # Before owner approval, agent cannot start/claim or self-approve.
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    with pytest.raises((DeskAccessError, ContinuityStoreError)):
        AgentDeskService(repo).act("claim", project_id=pid, request_id=request_id)

    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
    monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # Owner submits a plan WITHOUT --domain: spec_center resolves domain SPEC automatically.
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
            "更新规范 LSP-001 第 1 条款",
            "--original-request",
            "请按规范中心要求更新 docs/LSP-001.md",
            "--acceptance",
            "docs/LSP-001.md 已修订且工作区 diff 干净",
            "--kind",
            "iteration",
            "--scope",
            "docs/LSP-001.md",
            "--declared-dirty",
            "docs/LSP-001.md",
            "--risk",
            "仅改动文档表述",
            "--non-goal",
            "不修改 README 或其他工程",
            "--allowed-provider",
            "gemini",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复原 docs/LSP-001.md",
        ],
        catch_exceptions=False,
    )
    assert plan_res.exit_code == 0, plan_res.output
    plan = json.loads(plan_res.output)
    assert plan["change_id"].startswith("CHG-SPEC-")

    # Still pending owner PIN approval -> agent claim must stay refused.
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    with pytest.raises(ContinuityStoreError, match="已批准"):
        AgentDeskService(repo).act("claim", project_id=pid, request_id=request_id)
    with pytest.raises(PmFacadeError):
        PmFacadeService(repo).approve_pending_planning_scope_card(
            request_id,
            expected_plan_hash=plan["plan_hash"],
            approver="gemini",
            approval_evidence_ref="agent:forged",
            approval_pin=PIN,
        )
    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
    monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # Owner approves and focuses the mission.
    approved = PmFacadeService(repo).approve_pending_planning_scope_card(
        request_id,
        expected_plan_hash=plan["plan_hash"],
        approver="",
        approval_evidence_ref="",
        approval_pin=PIN,
    )
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="规范中心审批开工",
        summary="启动 LSP-001 修订",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=PIN,
    )

    # Approved agent claims and delivers inside isolated workstation.
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    source_roles = Path(__file__).resolve().parents[2] / "roles"
    if not role_pack_module.bundled_roles_dir().is_dir() and source_roles.is_dir():
        monkeypatch.setattr(role_pack_module, "bundled_roles_dir", lambda: source_roles)
    desk = AgentDeskService(repo)
    oriented = desk.act("orient", project_id=pid, request_id=request_id)
    role_info = oriented["role"]
    assert role_info["role_id"] == ExecutionRole.SPEC_GOVERNANCE.value
    assert role_info["status"] == "resolved"
    assert Path(role_info["skill_path"]).is_file()
    assert "spec-governance" in Path(role_info["skill_path"]).read_text(encoding="utf-8")
    assert Path(role_info["manifest_path"]).is_file()
    assert role_info["kind"] == "execution" and role_info["advisory_only"] is True
    assert set(role_info["allowed_commands"]) == {
        "auto-pm agent desk orient", "auto-pm agent desk claim", "auto-pm agent desk submit",
        "auto-pm role check", "auto-pm spec vault show",
    }
    assert role_info["gates"]
    assert oriented["scope_paths"] == ("docs/LSP-001.md",)
    assert [s["spec_id"] for s in oriented["specifications"]] == ["SPEC-001"]
    assert oriented["specifications"][0]["text"] == expected_spec_text

    claimed = desk.act("claim", project_id=pid, request_id=request_id)
    station = Path(claimed["workstation"])
    intent = DeskStore(repo).get_execution_intent("desk:" + approved.mission_id)
    assert intent is not None and intent.receipt.role is ExecutionRole.SPEC_GOVERNANCE

    # Editing an unapproved document outside the approved scope is refused on submit.
    (station / "docs" / "README.md").write_text("# 非批准改动\n", encoding="utf-8")
    with pytest.raises(DeskAccessError, match="批准的申报清单不一致"):
        desk.act("submit", project_id=pid, request_id=request_id)
    _git(station, "checkout", "--", "docs/README.md")

    # Delivering only the approved document succeeds and records a checkpoint.
    (station / "docs" / "LSP-001.md").write_text(
        "# 规范条文 001\n\n已按评审修订。\n", encoding="utf-8", newline="\n"
    )
    submitted = desk.act("submit", project_id=pid, request_id=request_id)
    assert submitted["run_state"] == "VERIFYING"
    assert submitted["next_action"] == "AWAIT_HUMAN_ACCEPTANCE"
    checkpoint_id = submitted["checkpoint_id"]

    # Reopen / onboard reads back the same order, checkpoint, and spec-only binding.
    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
    monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)
    onboard_report = AgentOnboardService(repo).onboard(project_id=pid)
    assert onboard_report["project"]["project_id"] == pid
    assert onboard_report["project"]["stack"] == "unknown"
    assert onboard_report["project"]["business_type"] == "spec_center"
    report = runner.invoke(cli, ["-w", str(repo), "agent", "onboard", "--project-id", pid, "--report"])
    assert report.exit_code == 0, report.output
    assert "业务类型" in report.output and "spec_center" in report.output and "unknown" in report.output
    assert "Python 和 PLC 仅为本次检查范围" not in report.output
    assert onboard_report["orders"]["acceptance_pending_missions"][0]["mission_id"] == approved.mission_id
    assert onboard_report["resume_pointers"]["missions"][0]["checkpoint_id"] == checkpoint_id
    assert onboard_report["specifications"]["applicable"][0]["spec_id"] == "SPEC-001"
    assert onboard_report["role"]["stack_execution_role"] == "unresolved"
    assert onboard_report["role"]["business_execution_role"] == ExecutionRole.SPEC_GOVERNANCE.value


def test_spec_center_isolates_same_change_number_across_separate_projects(
    isolated_env: Path,
) -> None:
    repo_a = isolated_env / "spec_center_a"
    repo_b = isolated_env / "spec_center_b"
    _init_doc_repo(repo_a)
    _init_doc_repo(repo_b)
    runner = CliRunner()

    open_a = json.loads(
        runner.invoke(
            cli, ["-w", str(repo_a), "studio", "open", "--business-type", "spec_center"], catch_exceptions=False
        ).output
    )
    open_b = json.loads(
        runner.invoke(
            cli, ["-w", str(repo_b), "studio", "open", "--business-type", "spec_center"], catch_exceptions=False
        ).output
    )
    pid_a = open_a["project_id"]
    pid_b = open_b["project_id"]
    assert pid_a != pid_b
    assert open_a["personal_state_root"] != open_b["personal_state_root"]

    chg_a = planning_changes(repo_a).create_change_request(
        pid_a, "SPEC", "REQ", ["MODULE"], "owner", "Spec Center A change", "Spec A necessity"
    )
    chg_b = planning_changes(repo_b).create_change_request(
        pid_b, "SPEC", "REQ", ["MODULE"], "owner", "Spec Center B change", "Spec B necessity"
    )
    assert chg_a.change_number == chg_b.change_number
    assert chg_a.change_number.startswith("CHG-SPEC-")

    read_a = planning_changes(repo_a).get_change_request(chg_a.change_number, project_id=pid_a)
    read_b = planning_changes(repo_b).get_change_request(chg_b.change_number, project_id=pid_b)
    assert read_a is not None and read_a.background == "Spec Center A change"
    assert read_b is not None and read_b.background == "Spec Center B change"
    assert planning_changes(repo_a).get_change_request(chg_a.change_number, project_id=pid_b) is None
    assert planning_changes(repo_b).get_change_request(chg_b.change_number, project_id=pid_a) is None


def test_tampered_business_type_registration_fails_closed(isolated_env: Path) -> None:
    repo = isolated_env / "tampered_spec_repo"
    _init_doc_repo(repo)
    runner = CliRunner()
    res = runner.invoke(
        cli, ["-w", str(repo), "studio", "open", "--business-type", "spec_center"], catch_exceptions=False
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    pid = payload["project_id"]
    slot = Path(payload["personal_state_root"])

    reg_path = business_type_registration_path(slot)
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    reg_path.write_text(json.dumps({**data, "business_type": "arbitrary_uncontrolled"}), encoding="utf-8")

    with pytest.raises(WorkspaceContextError, match="受控业务类型登记无效"):
        WorkspaceContextService(str(repo)).resolve(project_id=pid, start_path=repo)
    with pytest.raises(Exception, match="受控业务类型登记无效"):
        register_personal_business_type(repo, "spec_center")


def test_failed_business_type_registration_leaves_no_half_registered_slot(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()

    # 1. Invalid --business-type must fail before creating a personal slot.
    repo_invalid = isolated_env / "invalid_btype_repo"
    _init_doc_repo(repo_invalid)
    bad_choice = runner.invoke(
        cli, ["-w", str(repo_invalid), "studio", "open", "--business-type", "unknown_type"]
    )
    assert bad_choice.exit_code != 0
    assert personal_state_root(repo_invalid) is None

    with pytest.raises(PersonalWorkspaceError):
        register_personal_workspace(repo_invalid, business_type="unknown_type")
    assert personal_state_root(repo_invalid) is None

    # 2. Staging errors must not publish a bucket or affect an existing slot.
    repo_fail = isolated_env / "rollback_btype_repo"
    _init_doc_repo(repo_fail)

    existing = isolated_env / "existing"
    _init_doc_repo(existing)
    slot = register_personal_workspace(existing)
    original = (slot / "identity.json").read_bytes()
    write = personal._write_business_type

    def _boom(directory: Path, name: str, kind: str) -> None:
        write(directory, name, kind)
        raise PersonalWorkspaceError("模拟写入受控业务类型失败")

    monkeypatch.setattr(personal, "_write_business_type", _boom)
    res_fail = runner.invoke(
        cli, ["-w", str(repo_fail), "studio", "open", "--business-type", "spec_center"]
    )
    assert res_fail.exit_code != 0 and "模拟写入受控业务类型失败" in res_fail.output
    assert personal_state_root(repo_fail) is None
    assert not personal._path_bucket(repo_fail).exists()
    failed = runner.invoke(cli, ["-w", str(existing), "studio", "open", "--business-type", "spec_center"])
    assert failed.exit_code != 0 and "模拟写入受控业务类型失败" in failed.output
    assert personal_state_root(existing) == slot
    assert (slot / "identity.json").read_bytes() == original
    assert personal.read_personal_business_type(slot) == ""
    assert list(slot.iterdir()) == [slot / "identity.json"]


def test_concurrent_registration_preserves_published_winner(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = isolated_env / "concurrent"
    _init_doc_repo(repo)
    bucket = personal._path_bucket(repo)
    rename = Path.rename
    winner: dict[Path, bytes] = {}

    def publish_first(source: Path, target: Path) -> Path:
        if target == bucket:
            with monkeypatch.context() as other:
                other.setattr(Path, "rename", rename)
                slot = register_personal_workspace(repo)
                winner[slot] = (slot / "identity.json").read_bytes()
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", publish_first)
    result = CliRunner().invoke(cli, ["-w", str(repo), "studio", "open", "--business-type", "spec_center"])
    assert result.exit_code != 0 and "业务类型登记在打开期间改变" in result.output
    active = personal_state_root(repo)
    assert active is not None and winner == {active: (active / "identity.json").read_bytes()}
    assert personal.read_personal_business_type(active) == ""
    assert not list(bucket.parent.glob(".opening-*"))


def test_type_registration_does_not_reattach_detached_slot(isolated_env: Path) -> None:
    repo = isolated_env / "detached"
    _init_doc_repo(repo)
    slot = register_personal_workspace(repo)
    personal.detach_personal_root(repo, slot)
    before = {file.name: file.read_bytes() for file in slot.iterdir()}
    with pytest.raises(PersonalWorkspaceError, match="先确认重新接管"):
        register_personal_workspace(repo, reattach=True, business_type="spec_center")
    assert personal_state_root(repo, include_detached=True) == slot
    assert {file.name: file.read_bytes() for file in slot.iterdir()} == before
