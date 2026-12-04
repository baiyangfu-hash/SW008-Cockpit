"""A personal and a shared change may have the very same number."""

from __future__ import annotations

import json
import secrets
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.api import CockpitApiError, CockpitClient
from auto_pm.application.change_facade import ChangeFacade
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.project_service import ProjectService
from auto_pm.contracts.intake import IntakeClassification
from auto_pm.contracts.plan_checklist import PlanChecklist, parse_acceptance_check
from auto_pm.contracts.pm_facade import PlanningExecutionGrant, PmIntent
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.ledger_reconciler import LedgerReconciler
from auto_pm.domain.change.path_resolver import find_ledger_file
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_planning import personal_project_cabinet
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

PID = "SW-2099-941"


def commit(root):
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=m1@example.invalid",
            "commit",
            "-qm",
            "synthetic inputs",
        ],
        check=True,
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    for key in ("XDG_DATA_HOME", "LOCALAPPDATA", "HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(profile))
    root = tmp_path / "workspace"
    project = root / f"{PID}_Synthetic"
    project.mkdir(parents=True)
    (project / ".copier-answers.yml").write_text(
        json.dumps(
            {
                "project_id": PID,
                "project_name": "Synthetic",
                "business_line": "SW",
                "stack": "python",
            }
        ),
        encoding="utf-8",
    )
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir()
    registry.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [
                    {
                        "project_id": PID,
                        "project_root": project.name,
                        "development_root": project.name,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    (specs / "sample.md").write_text("synthetic spec", encoding="utf-8")
    (specs / "spec_registry.json").write_text(
        json.dumps(
            {
                "specs": {
                    key: {
                        "domain": key,
                        "lifecycle": "stable",
                        "version": "1",
                        "canonical_path": specs.name + "/sample.md",
                    }
                    for key in ("python", "plc")
                }
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-qb", "main", str(root)], check=True)
    pin = secrets.token_urlsafe(24)
    ApprovalProofService(root).write_working_keys([make_key("Synthetic reviewer", pin)])
    commit(root)
    return root, project, pin


def make_change(service, title, *, number=None):
    return service.create_change_request(
        PID, "SCPT", "DEF", ["MODULE"], "fixture", title, "synthetic test", change_number=number
    )


def invoke(root, args, expected):
    result = CliRunner().invoke(cli, ["-w", str(root), *args])
    assert result.exit_code == expected, (result.output, result.exception)
    return result.output


def test_private_ledger_gate_and_fix_leave_shared_namesake_unchanged(workspace):
    root, project, _ = workspace
    state = register_personal_workspace(root)
    personal = make_change(planning_changes(root), "private")
    shared = make_change(ChangeService(str(root)), "shared", number=personal.change_number)
    commit(root)
    assert shared.change_number == personal.change_number
    private_ledger = Path(find_ledger_file(str(personal_project_cabinet(state, PID))))
    shared_ledger = Path(find_ledger_file(str(project)))
    shared_bytes = shared_ledger.read_bytes()
    private_ledger.unlink()

    assert personal.change_number in invoke(root, ["ledger", "reconcile", PID], 2)
    assert personal.change_number in invoke(root, ["change", "verify", PID, "--ledger-check"], 2)
    invoke(root, ["ledger", "reconcile", PID, "--shared"], 0)
    invoke(root, ["change", "--shared", "verify", PID, "--ledger-check"], 0)
    invoke(root, ["ledger", "reconcile", PID, "--fix"], 0)
    invoke(root, ["change", "verify", PID, "--ledger-check"], 0)
    # The professional GUI checks the same private cabinet and reports its state after repair.
    private_ledger.unlink()
    gui = ChangeFacade(
        project_service=ProjectService(str(root)),
        ledger_reconciler=LedgerReconciler(),
        workspace_root=str(root),
    )
    assert gui.reconcile_ledger(PID).payload.missing_in_ledger == [personal.change_number]
    assert gui.reconcile_ledger(PID, auto_fix=True).payload.is_clean
    assert private_ledger.is_file()
    assert shared_ledger.read_bytes() == shared_bytes
    assert not subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"])


def test_unregistered_team_checkout_keeps_shared_tracking_gate(workspace):
    root, project, _ = workspace
    change = make_change(ChangeService(str(root)), "team")
    assert change.change_number in invoke(root, ["change", "verify", PID, "--ledger-check"], 2)
    commit(root)
    invoke(root, ["change", "verify", PID, "--ledger-check"], 0)
    Path(find_ledger_file(str(project))).unlink()
    assert change.change_number in invoke(root, ["ledger", "reconcile", PID], 2)


def prepared_plan(root):
    state = register_personal_workspace(root)
    ContinuityStore(root).initialize("2099-01-01T00:00:00+00:00", "synthetic")
    intent = PmIntent(
        subject_project_id=PID,
        request_id="REQ-M1-LEDGER",
        objective="Audit isolated plan",
        acceptance_criteria=("report checked",),
    )
    grant = PlanningExecutionGrant(
        adapter="manual",
        approved_model="manual",
        declared_dirty_paths=("report.txt",),
        plan_checklist=PlanChecklist(
            original_request=intent.objective,
            safety_circuit="否",
            rollback="restore report",
            acceptance_checks=(parse_acceptance_check("git diff --check => 0"),),
        ),
    )
    card = PmFacadeService(root).create_planning_scope_card(
        intent,
        scope_paths=("report.txt",),
        risks=("sample conflict",),
        non_goals=("no deployment",),
        execution_grant=grant,
        classification=IntakeClassification(kind="BUG", domain="SCPT", impact_scope=("MODULE",)),
    )
    make_change(ChangeService(str(root)), "Shared namesake", number=card.change_id)
    commit(root)
    return state, card


def read_change_pair(root, card):
    return tuple(
        s.get_change_request(card.change_id, PID).status
        for s in (planning_changes(root), ChangeService(str(root)))
    )


def test_sdk_bad_hash_and_absent_proof_do_not_change_either_cabinet(workspace):
    root, project, _ = workspace
    state, card = prepared_plan(root)
    documents = [*state.rglob("*.md"), *project.rglob("*.md")]
    before = {f: f.read_bytes() for f in documents}
    client = CockpitClient(root, PID)
    with pytest.raises(CockpitApiError, match="plan_hash"):
        client.approve_plan(
            card.model_copy(update={"scope_paths": ("other.txt",)}),
            approver="",
            approval_evidence_ref="",
        )
    with pytest.raises(CockpitApiError):
        client.approve_plan(card, approver="", approval_evidence_ref="")
    assert read_change_pair(root, card) == ("draft", "draft")
    assert all(f.read_bytes() == data for f, data in before.items())
    assert not list(state.rglob("DEC-*.json"))


@pytest.mark.parametrize("entry", ["sdk", "cli-full"])
def test_approval_uses_original_private_ledger(workspace, monkeypatch, entry):
    root, _, pin = workspace
    _, card = prepared_plan(root)
    if ApprovalProofService(root).cockpit_readiness().status == "BLOCKED":
        pytest.skip(
            "Host ancestor approval policy unreadable; preserve real proof and run on clean Windows"
        )
    if entry == "sdk":
        decision = CockpitClient(root, PID).approve_plan(
            card, approver="", approval_evidence_ref="", approval_pin=pin
        )
        assert decision.change_id == card.change_id
    else:
        # Supply terminal input for this isolated synthetic reviewer. Native PIN validation still runs.
        from auto_pm.ui.cli import approval_pin

        monkeypatch.setattr(approval_pin, "_stdin_is_tty", lambda: True)
        monkeypatch.setattr(approval_pin, "_prompt_hidden", lambda _prompt: pin)
        result = invoke(
            root,
            [
                "pm",
                "approve",
                "--project-id",
                PID,
                "--request-id",
                card.request_id,
                "--plan-hash",
                card.plan_hash,
                "--objective",
                "Audit isolated plan",
                "--acceptance",
                "report checked",
                "--scope",
                "report.txt",
                "--risk",
                "sample conflict",
                "--non-goal",
                "no deployment",
                "--adapter",
                "manual",
                "--approved-model",
                "manual",
                "--declared-dirty",
                "report.txt",
                "--original-request",
                "Audit isolated plan",
                "--safety-circuit",
                "否",
                "--check",
                "git diff --check => 0",
                "--rollback",
                "restore report",
                "--kind",
                "bug",
                "--domain",
                "SCPT",
                "--impact-scope",
                "MODULE",
            ],
            0,
        )
        assert "AUTHORIZED" in result
    assert read_change_pair(root, card) == ("approved", "draft")
    assert not subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"])
