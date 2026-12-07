"""Installed, synthetic regressions for the authoritative studio operating-state gates."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from auto_pm.application.core import long_run_service, release_ops, release_wiring
from auto_pm.application.core.acceptance_runner import run_acceptance_checks
from auto_pm.application.core.agent_worktree_service import AgentWorktreeError, AgentWorktreeService
from auto_pm.application.core.ai_handoff_service import AiHandoffService, HandoffError
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.claim_service import ClaimError, ClaimService
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.pm_closure_service import PmClosureError, PmClosureService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.application.core.pr_open_service import PrOpenRefusedError, PrOpenService
from auto_pm.application.core.release_deploy import DeployError
from auto_pm.application.core.release_deploy_check import Preflight
from auto_pm.application.core.studio_state_service import transition
from auto_pm.application.core.work_registry_service import WorkRegistryError, WorkRegistryService
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.application.delivery.archive_manager import ArchiveManager
from auto_pm.contracts.continuity import WorkKind
from auto_pm.contracts.intake import IntakeKind
from auto_pm.contracts.plan_checklist import AcceptanceCheck
from auto_pm.contracts.pm_facade import PmIntent
from auto_pm.infrastructure.continuity_backup import ContinuityBackupError, ContinuityBackupService
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.infrastructure.state_backup import StateBackupError, StateBackupService


@pytest.fixture
def studio(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for key in AGENT_MARKERS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "workspace"
    root.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, timeout=30)
    git("init", "-q", "-b", "main")
    pin = secrets.token_urlsafe(32)
    ApprovalProofService(root).write_working_keys([make_key("Synthetic owner", pin, n=2**10)])
    (root / "test-input.txt").write_text("unchanged", encoding="utf-8")
    (root / "check.py").write_text("from pathlib import Path\nPath('checked').touch()\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Synthetic", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "test data")
    register_personal_workspace(root)
    pid, = WorkspaceContextService(str(root)).registered_project_ids()
    def change_mode(action, **kwargs):
        return transition(root, project_id=pid, action=action, pin=pin, **kwargs)
    return root, pid, change_mode


def create_work(service, pid, work_id):
    return service.create_work(
        work_id=work_id, subject_project_id=pid, kind=WorkKind.TEST, owner="synthetic",
        title="Offline check", scope_paths=["test-input.txt"], source_fingerprint=work_id,
        idempotency_key=work_id, read_only=True,
    )


@pytest.mark.parametrize("paused", [True, False], ids=["paused", "maintenance"])
def test_held_state_blocks_business_and_preserves_existing_work(studio, paused):
    root, pid, change_mode = studio
    service = WorkRegistryService(root)
    service.initialize()
    original = create_work(service, pid, "WORK-ONE")
    handoffs = AiHandoffService(root)
    skill = sorted(handoffs.ALLOWED_EXECUTOR_SKILLS)[0]
    request = handoffs.create_request(pid, skill, "Inspect a synthetic file")
    if paused:
        change_mode("pause")
        mode = "PAUSED"
    else:
        change_mode("enter-maintenance", reason="Inspect hooks", condition="hooks checked", target="hooks")
        mode = "MAINTENANCE"
    # Test the storage and external side-effect boundaries directly. Callers with
    # cached services and leases must see changes made after they were created.
    with pytest.raises(WorkRegistryError, match=mode):
        create_work(service, pid, "WORK-TWO")
    with pytest.raises(ClaimError, match=mode):
        ClaimService(root).open("NEW", paths=["test-input.txt"], goal="inspect", owner="synthetic")
    with pytest.raises(AgentWorktreeError, match=mode):
        AgentWorktreeService(root).open("codex", "NEW", fetch=False)
    with pytest.raises(HandoffError, match=mode):
        handoffs.start_request(request["request_id"], executor_id="synthetic")
    with pytest.raises(PmClosureError, match=mode):
        PmClosureService(root).complete_closure("CLOSURE-ONE", idempotency_key="test-close")
    with pytest.raises(ContinuityBackupError, match="无法安全原地恢复"):
        ContinuityBackupService(root).restore(root / "test-input.txt")
    with pytest.raises(StateBackupError, match=mode):
        StateBackupService(root).pull()
    with pytest.raises(ValueError, match=mode), ArchiveManager(root).mutation_lock():
        pytest.fail("closed studios cannot start assembling a shared delivery")
    with pytest.raises(PrOpenRefusedError, match=mode):
        PrOpenService(root).open(None)  # Refused before it can inspect the PR or call GitHub.
    with pytest.raises(long_run_service.LongRunError, match=mode):
        long_run_service.start(root, "offline-check", [sys.executable, "check.py"], cwd=root)
    with pytest.raises(release_ops.ReleaseOpsError, match=mode):
        release_ops.rollback(root, root / "absent-backup", lambda _: {})
    report = Preflight(commit="0" * 40, release_id="synthetic")
    with pytest.raises(DeployError, match=mode) as refused:
        release_wiring.real_deploy(root, report, approver="Synthetic owner", confirm_ref="synthetic",
                                   card_file=None, drill_script=root / "check.py")
    assert not refused.value.pointers_moved
    check = AcceptanceCheck(command=f'"{Path(sys.executable).as_posix()}" check.py', expected_exit_code=0)
    result, = run_acceptance_checks([check], cwd=root)
    assert not result.passed and result.exit_code is None and mode in result.error
    assert not (root / "checked").exists()
    assert handoffs.get_request(request["request_id"])["status"] == "pending"
    assert service.get_work("WORK-ONE") == original
    assert (root / "test-input.txt").read_text() == "unchanged"
    if not paused:
        change_mode("end-maintenance")
    change_mode("resume")
    assert create_work(service, pid, "WORK-TWO").work_id == "WORK-TWO"
    assert service.get_work("WORK-ONE") == original
    assert run_acceptance_checks([check], cwd=root)[0].passed
    assert (root / "checked").is_file()


def test_private_raw_and_pre_authorization_can_be_saved_during_pause(studio):
    root, pid, change_mode = studio
    change_mode("pause")  # first save in this private workspace
    pm = PmFacadeService(root)
    intent = PmIntent(subject_project_id=pid, objective="Keep a draft",
                      acceptance_criteria=("owner reviews it",), request_id="RAW-DRAFT")
    draft = pm.create_classified_planning_draft(intent, IntakeKind.ITERATION)
    intake = PmIntakeService(root)
    args = dict(request_id="RAW-NOTE", project_id=pid, title="Note", original_words="Inspect later",
                kind_hint=IntakeKind.ITERATION, recorded_by="synthetic")
    note, created = intake.note(**args)
    assert created and note.original_words == args["original_words"]
    assert pm.create_classified_planning_draft(intent, IntakeKind.ITERATION) == draft
    assert not (root / ".auto-pm" / "continuity.db").exists()
    change_mode("enter-maintenance", reason="Check the journal", condition="Readable", target="ledger")
    with pytest.raises(PmIntakeError, match="MAINTENANCE"):
        intake.note(**{**args, "request_id": "NEW-NOTE"})
    with pytest.raises(PmFacadeError, match="MAINTENANCE"):
        pm.create_planning_draft(intent.model_copy(update={"request_id": "NEW-DRAFT"}))


def test_pause_after_provider_launch_returns_pending_for_original_run(studio, monkeypatch):
    """The synthetic process starts once; a pause before its receipt must not claim success or restart it."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from auto_pm.application.core.execution_supervisor_service import ExecutionSupervisorError
    from auto_pm.application.core.local_execution_orchestrator import LocalExecutionOrchestrator
    from auto_pm.infrastructure.local_executor import LocalHandshakeStatus
    from auto_pm.infrastructure.studio_guard import studio_write

    root, _, change_mode = studio
    run_id, operation_id = "RUN-SYNTHETIC", "OP-SYNTHETIC"
    digest = "a" * 64
    lease = SimpleNamespace(run_id=run_id, owner_id="synthetic", version=1, expires_at="2099-01-01T00:00:00+00:00")
    store, executor, supervisor = Mock(), Mock(), Mock()
    store.workspace_root = root
    store.get_execution_start_claim.return_value = None
    store.get_lease.return_value = lease
    store.get_run.return_value = SimpleNamespace(version=1)
    store.claim_execution_start.return_value = (SimpleNamespace(claim_sha256=digest), True)
    # A real, bounded local child stands in for a provider in this test.
    executor.start.side_effect = lambda _: subprocess.Popen([sys.executable, str(root / "check.py")], cwd=root)

    def handshake(process, **_):
        process.wait(timeout=15)
        change_mode("pause")
        return SimpleNamespace(status=LocalHandshakeStatus.PROCESS_EXITED, evidence=None, error="No handshake")

    def fail_claimed_ready(*_, **__):
        with studio_write(root, "finish_run", ExecutionSupervisorError):
            pytest.fail("a paused studio must not advance the Run")

    executor.handshake.side_effect = handshake
    supervisor.fail_claimed_ready.side_effect = fail_claimed_ready
    orchestrator = LocalExecutionOrchestrator(root, store=store, executor=executor, supervisor=supervisor)
    monkeypatch.setattr(orchestrator, "_assert_materialization", lambda _: None)
    plan = SimpleNamespace(operation_id=operation_id, run_id=run_id, approved_model="synthetic",
                           repository_path=str(root), declared_dirty_paths=(), objective="offline check",
                           request_sha256=digest, marker_sha256=digest)
    dispatch = SimpleNamespace(
        intent=SimpleNamespace(operation_id=operation_id, receipt=SimpleNamespace(run_id=run_id, executor_id="synthetic")),
        receipt=SimpleNamespace(owner_id="synthetic"), lease=SimpleNamespace(token="fixture-token"),
    )
    receipt = orchestrator.execute(
        dispatch=dispatch, microtask=SimpleNamespace(plan=plan, commit="a" * 40),
        lease_token_environment="SYNTHETIC_LEASE",
    )
    assert (receipt.status, receipt.operation_id, receipt.run_id, receipt.claim_sha256) == (
        "PENDING", operation_id, run_id, digest,
    )
    executor.start.assert_called_once()
    assert receipt.projection_sha256 is None and receipt.exit_code is None
    assert (root / "checked").exists()
