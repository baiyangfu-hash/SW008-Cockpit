"""Standalone installed-wheel acceptance tests for bundled role packs and `agent desk orient`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import auto_pm
import auto_pm.application.core.role_pack_service as role_pack_module
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.role_pack_service import bundled_roles_dir
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.ui.cli.__main__ import cli

EXPECTED_ROLES = [
    "fullstack-engineer",
    "plc-electrical-engineer",
    "product-pm",
    "spec-governance",
    "test-engineer",
    "ui-designer",
]


def _require_bundled_roles() -> Path:
    """Assert bundled roles exist in installed wheels; skip only in uninstalled source checkouts."""
    bundled = bundled_roles_dir()
    if bundled.is_dir():
        return bundled
    source_roles = Path(auto_pm.__file__).resolve().parents[1] / "roles"
    if source_roles.is_dir():
        pytest.skip("Running directly from uninstalled source checkout; built wheel bundles auto_pm/bundled_roles.")
    raise AssertionError(f"Installed wheel is missing bundled role library at {bundled}")


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return tmp_path


def _git(repo: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _init_registered_project(
    repo: Path,
    *,
    pid: str,
    pin: str,
    stack: str,
    include_unrelated_roles_dir: bool = False,
) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")

    if include_unrelated_roles_dir:
        # Simulate an ordinary user project that already has its own unrelated `roles/` folder.
        unrelated = repo / "roles"
        unrelated.mkdir(parents=True, exist_ok=True)
        (unrelated / "rbac.py").write_bytes(b"ROLES = ('admin', 'operator')\n")

    project_dir = repo / pid
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / ".copier-answers.yml").write_bytes(
        json.dumps({"project_id": pid, "project_name": "Synthetic", "stack": stack, "business_line": "SW"}).encode()
    )
    if stack == "python":
        (project_dir / "pyproject.toml").write_bytes(b'[project]\nname = "demo"\nversion = "0.1.0"\n')
        (project_dir / "app.py").write_bytes(b"VALUE = 1\n")
        (project_dir / "test_app.py").write_bytes(
            b"from app import VALUE\n\n\ndef test_value() -> None:\n    assert VALUE == 2\n"
        )
    else:
        (project_dir / "note.txt").write_bytes(b"v0\n")

    ApprovalProofService(repo).write_working_keys([make_key("SyntheticOwner", pin, n=1024)])
    registry = repo / REGISTRY
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_bytes(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {
                        "project_id": pid,
                        "project_root": pid,
                        "development_root": pid,
                    }
                ],
            },
            ensure_ascii=False,
        ).encode()
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init synthetic project")
    return project_dir


def _bind_synthetic_spec_vault(root: Path) -> Path:
    vault = root / "external-spec-vault"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "PY-101.md").write_bytes(b"---\nspec_id: PY-101\nversion: '1.0'\n---\n# Synthetic Python Spec\n")
    (vault / "PLC-101.md").write_bytes(b"---\nspec_id: PLC-101\nversion: '1.0'\n---\n# Synthetic PLC Spec\n")
    (vault / "spec_registry.json").write_bytes(
        json.dumps(
            {
                "schema_version": "spec-registry.v1",
                "specs": {
                    "PY-101": {
                        "domain": "python",
                        "lifecycle": "active",
                        "canonical_path": "PY-101.md",
                        "version": "1.0",
                    },
                    "PLC-101": {
                        "domain": "plc",
                        "lifecycle": "active",
                        "canonical_path": "PLC-101.md",
                        "version": "1.0",
                    },
                },
            },
            ensure_ascii=False,
        ).encode()
    )
    bind_spec_vault(vault)
    return vault


def test_installed_role_cli_works_and_unrelated_roles_dir_does_not_shadow_bundled(
    isolated_env: Path,
) -> None:
    """Installed wheel must expose bundled roles and ignore unrelated user `roles/` directories."""
    bundled = _require_bundled_roles()
    assert sorted(p.name for p in bundled.iterdir() if p.is_dir() and p.name != "shared") == EXPECTED_ROLES

    runner = CliRunner()
    for folder_name, setup_roles in (
        ("empty-user-folder", False),
        ("user-folder-with-empty-roles", True),
    ):
        workspace = isolated_env / folder_name
        workspace.mkdir()
        if setup_roles:
            (workspace / "roles").mkdir()
        before = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*"))

        listed = runner.invoke(cli, ["-w", str(workspace), "role", "list"])
        assert listed.exit_code == 0, listed.output
        assert listed.output.strip().splitlines() == EXPECTED_ROLES

        checked = runner.invoke(cli, ["-w", str(workspace), "role", "check", "--json"])
        assert checked.exit_code == 0, checked.output
        payload = json.loads(checked.output)
        assert payload["ok"] is True
        assert payload["roles"] == EXPECTED_ROLES
        assert payload["findings"] == []

        after = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob("*"))
        assert after == before


def test_installed_orient_resolves_bundled_role_and_completes_synthetic_delivery_and_acceptance(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end installed-wheel test without source repo:
    unrelated `roles/` does not shadow bundled roles; orient -> read role -> missing/mismatched pack checks
    -> isolated claim/submit -> owner accept on the same work order.
    """
    bundled = _require_bundled_roles()

    runner = CliRunner()
    pin = "RoleOrientPin01"
    pid = "SW-2099-951"
    req_id = "REQ-ROLE-PY-001"
    repo = isolated_env / "user-python-project"
    _init_registered_project(repo, pid=pid, pin=pin, stack="python", include_unrelated_roles_dir=True)
    _bind_synthetic_spec_vault(isolated_env)

    ContinuityStore(repo).initialize("2026-12-07T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("deepseek")
    cred_file = isolated_env / "deepseek.key"
    DeskCredentialStore(repo).issue_to_file("deepseek", pin=pin, destination=cred_file)

    planned = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "pm",
            "plan",
            "--project-id",
            pid,
            "--request-id",
            req_id,
            "--objective",
            "更新合成 Python 模块常量并跑通测试",
            "--acceptance",
            "app.py 中 VALUE 等于 2 且质量检查通过",
            "--kind",
            "iteration",
            "--scope",
            f"{pid}/app.py",
            "--scope",
            f"{pid}/test_app.py",
            "--declared-dirty",
            f"{pid}/app.py",
            "--risk",
            "示例变更风险",
            "--non-goal",
            "不改外部文件",
            "--allowed-provider",
            "deepseek",
            "--original-request",
            "更新合成 Python 模块常量并跑通测试",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复原文件",
        ],
    )
    assert planned.exit_code == 0, planned.output
    plan_hash = json.loads(planned.output)["plan_hash"]

    approved = PmFacadeService(repo).approve_pending_planning_scope_card(
        req_id,
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )
    MissionSwitchService(repo).switch(
        project_id=pid,
        to_mission_id=approved.mission_id,
        reason="开始执行合成 Python 工单",
        summary="首次聚焦",
        as_owner="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    def invoke_desk(action: str) -> dict[str, Any]:
        monkeypatch.setenv("AUTO_PM_AGENT", "deepseek")
        monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
        try:
            res = runner.invoke(
                cli,
                ["-w", str(repo), "agent", "desk", action, "--project-id", pid, "--request-id", req_id],
            )
            assert res.exit_code == 0, res.output
            parsed: dict[str, Any] = json.loads(res.output)
            return parsed
        finally:
            monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
            monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    # 1. Even though repo already has an unrelated `roles/rbac.py`, orient resolves the bundled role pack!
    assert (repo / "roles" / "rbac.py").is_file()
    oriented = invoke_desk("orient")
    assert oriented["next_action"] == "CLAIM"
    assert oriented["specifications"][0]["spec_id"] == "PY-101"

    role = oriented["role"]
    assert role["status"] == "resolved"
    assert role["role_id"] == "fullstack-engineer"
    assert role["source"] == "bundled"
    assert role["advisory_only"] is True
    assert role["reason"] == ""
    assert "pytest" in role["gates"]
    assert "quality_gate_results" in role["receipt_fields"]

    # Agent opens the returned readable role description & manifest directly.
    skill_path = Path(role["skill_path"])
    manifest_path = Path(role["manifest_path"])
    assert skill_path.is_file() and manifest_path.is_file()
    assert skill_path.resolve().is_relative_to(bundled.resolve())
    assert "fullstack-engineer" in skill_path.read_text(encoding="utf-8")
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["id"] == "fullstack-engineer"
    # Bundled roles must never be copied into the user's project directory.
    assert not (repo / "roles" / "fullstack-engineer").exists()
    assert not (repo / pid / "roles").exists()

    # 2. Missing-pack negative verification on the EXACT SAME work order!
    incomplete_roles = isolated_env / "bundled-missing-fullstack"
    shutil.copytree(bundled, incomplete_roles)
    shutil.rmtree(incomplete_roles / "fullstack-engineer")
    with monkeypatch.context() as missing_ctx:
        missing_ctx.setattr(role_pack_module, "bundled_roles_dir", lambda: incomplete_roles)
        missing_orient = invoke_desk("orient")
    missing_role = missing_orient["role"]
    assert missing_role["status"] == "missing_pack"
    assert missing_role["role_id"] == "fullstack-engineer"
    assert missing_role["skill_path"] == ""
    assert missing_role["advisory_only"] is True
    assert "fullstack-engineer" in missing_role["reason"]
    # Ledger authority and order boundaries stay untouched even when the advisory role pack is missing.
    assert missing_orient["mission_id"] == approved.mission_id
    assert missing_orient["scope_paths"] == [f"{pid}/app.py", f"{pid}/test_app.py"]
    assert missing_orient["next_action"] == "CLAIM"

    # 3. Mismatched SKILL.md front matter vs role.json (RP-004) must NOT report `resolved`!
    mismatched_roles = isolated_env / "bundled-mismatched-skill"
    shutil.copytree(bundled, mismatched_roles)
    (mismatched_roles / "fullstack-engineer" / "SKILL.md").write_bytes(
        b"---\nname: wrong-role-id\ndescription: mismatched skill\n---\n# Wrong\n"
    )
    with monkeypatch.context() as mismatch_ctx:
        mismatch_ctx.setattr(role_pack_module, "bundled_roles_dir", lambda: mismatched_roles)
        mismatched_orient = invoke_desk("orient")
    mismatched_role = mismatched_orient["role"]
    assert mismatched_role["status"] == "invalid_pack"
    assert mismatched_role["role_id"] == "fullstack-engineer"
    assert mismatched_role["skill_path"] == ""
    assert mismatched_role["advisory_only"] is True
    assert "SKILL.md" in mismatched_role["reason"] and "wrong-role-id" in mismatched_role["reason"]
    assert mismatched_orient["mission_id"] == approved.mission_id
    assert mismatched_orient["next_action"] == "CLAIM"

    # 4. Complete real isolated claim -> edit -> submit (independent QC) -> owner accept on the same order.
    claimed = invoke_desk("claim")
    station = Path(claimed["workstation"])
    (station / pid / "app.py").write_bytes(b"VALUE = 2\n")
    submitted = invoke_desk("submit")
    assert submitted["mission_state"] == "ACCEPTANCE_PENDING"
    assert submitted["next_action"] == "AWAIT_HUMAN_ACCEPTANCE"

    accepted = PmFacadeService(repo).accept(approved.mission_id, approval_pin=pin)
    assert accepted.mission_state.value in {"ACCEPTED", "CLOSED"}
    final_orient = invoke_desk("orient")
    assert final_orient["mission_state"] in {"ACCEPTED", "CLOSED"}
    assert final_orient["next_action"] in {"AWAIT_DELIVERY", "COMPLETE"}
    assert final_orient["role"]["role_id"] == "fullstack-engineer"
    assert final_orient["role"]["status"] == "resolved"


def test_orient_unresolved_stack_reports_explicit_reason_without_guessing(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unregistered project stack must return unresolved with explicit reason, never silently guessing a role."""
    runner = CliRunner()
    pin = "RoleUnknownPin01"
    pid = "SW-2099-952"
    req_id = "REQ-ROLE-UNK-001"
    repo = isolated_env / "unknown-stack-project"
    _init_registered_project(repo, pid=pid, pin=pin, stack="unknown")
    _bind_synthetic_spec_vault(isolated_env)

    ContinuityStore(repo).initialize("2026-12-07T00:00:00Z", "synthetic")
    AgentRegistryService(repo).register("deepseek")
    cred_file = isolated_env / "deepseek-unk.key"
    DeskCredentialStore(repo).issue_to_file("deepseek", pin=pin, destination=cred_file)

    planned = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "pm",
            "plan",
            "--project-id",
            pid,
            "--request-id",
            req_id,
            "--objective",
            "未知技术栈只读上岗核验",
            "--acceptance",
            "仅核验 orient 岗位解析不猜测",
            "--kind",
            "iteration",
            "--domain",
            "DOCU",
            "--scope",
            f"{pid}/note.txt",
            "--declared-dirty",
            f"{pid}/note.txt",
            "--risk",
            "示例风险",
            "--non-goal",
            "不改其他文件",
            "--allowed-provider",
            "deepseek",
            "--original-request",
            "未知技术栈只读上岗核验",
            "--safety-circuit",
            "否",
            "--check",
            "git -C {worktree} diff --check => 0",
            "--rollback",
            "恢复原文件",
        ],
    )
    assert planned.exit_code == 0, planned.output
    plan_hash = json.loads(planned.output)["plan_hash"]
    PmFacadeService(repo).approve_pending_planning_scope_card(
        req_id,
        expected_plan_hash=plan_hash,
        approver="",
        approval_evidence_ref="",
        approval_pin=pin,
    )

    monkeypatch.setenv("AUTO_PM_AGENT", "deepseek")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(cred_file))
    try:
        res = runner.invoke(
            cli,
            ["-w", str(repo), "agent", "desk", "orient", "--project-id", pid, "--request-id", req_id],
        )
        assert res.exit_code == 0, res.output
        payload = json.loads(res.output)
    finally:
        monkeypatch.delenv("AUTO_PM_AGENT", raising=False)
        monkeypatch.delenv("AUTO_PM_DESK_CREDENTIAL_FILE", raising=False)

    role = payload["role"]
    assert role["status"] == "unresolved"
    assert role["role_id"] == ""
    assert role["advisory_only"] is True
    assert "unknown" in role["reason"]
    assert payload["next_action"] == "REVIEW_EXECUTION_STACK"
    assert "暂不能领单" in payload["reason"]
    assert not (repo / "roles").exists()
