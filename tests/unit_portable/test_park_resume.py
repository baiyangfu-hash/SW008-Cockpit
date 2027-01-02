"""Read-only recovery across a pause, using contract rows without signing or opening a desk."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from auto_pm.application.core.continuity_query_service import (
    ContinuityQueryError,
    ContinuityQueryService,
)
from auto_pm.application.core.lease_handover_service import LeaseHandoverError, LeaseHandoverService
from auto_pm.application.core.recovery_plan_service import RecoveryPlanError, RecoveryPlanService
from auto_pm.contracts.continuity import (
    CheckpointItem,
    LeaseItem,
    RunItem,
    RunState,
    WorkItem,
    WorkKind,
    WorkState,
)
from auto_pm.contracts.lease_reclaim import PARKED_TOKEN_PREFIX
from auto_pm.contracts.mission import (
    AuthorityAudit,
    AuthorityEnvelope,
    Mission,
    MissionPark,
    MissionState,
)
from auto_pm.contracts.workspace_context import ContextProject, WorkspaceContext
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError

START = datetime(2026, 1, 1, tzinfo=UTC)
EXPIRY = START + timedelta(minutes=30)
PID = "SW-2099-007"


@pytest.fixture
def paused(tmp_path):
    # Only the read model is supplied. No product approvals, accounts or ledger writes.
    query = ContinuityQueryService(tmp_path, now=lambda: EXPIRY + timedelta(minutes=1))
    query._resume._contexts.resolve = Mock(return_value=WorkspaceContext(
        workspace_root=str(tmp_path), resolution_source="explicit", subject_project_id=PID,
        subject=ContextProject(project_id=PID, name="sample", path=".", stack="python",
                               phase="test", source="unit"),
        development_root=".", read_set=(), evidence_id="unit",
    ))
    store = Mock(spec=ContinuityStore, db_path=tmp_path / "unused.db")
    query._resume._store = store
    store.ledger_exists.return_value = True
    store.list_live_runs_under_finished_work.return_value = ()
    store.list_planning_workflow.return_value = ()
    store.lease_hold_status.return_value = {"renewals": 0}
    scope = ("sample.py",)
    audit = AuthorityAudit(created_by="unit", approved_by="unit", created_at=START,
                           approved_at=START, source_fingerprint="sha256:" + "0" * 64)
    authority = AuthorityEnvelope(
        envelope_id="unit", subject_project_id=PID, change_id="CHG-TEST", decision_id="DEC-TEST",
        scope_paths=scope, valid_from=START, expires_at=START + timedelta(days=1), audit=audit,
    )
    mission = Mission(
        mission_id="MSN-TEST", subject_project_id=PID, title="test", objective="test",
        state=MissionState.BLOCKED, root_work_id="WORK-TEST", acceptance_criteria=("read",),
        authority=authority, created_by="unit", created_at=START, updated_at=START,
    )
    store.list_active_missions.return_value = (mission,)
    timestamps = dict(created_at=START.isoformat(), updated_at=START.isoformat(), version=2)
    work = WorkItem(
        work_id=mission.root_work_id, subject_project_id=PID, kind=WorkKind.TEST, title="test",
        state=WorkState.IN_PROGRESS, owner="unit", read_only=False, authorization_ref="DEC-TEST",
        scope_paths=scope, scope_hash="unit", source_fingerprint=audit.source_fingerprint, **timestamps,
    )
    store.list_works.return_value = (work,)
    store.get_work.return_value = work
    run = RunItem(
        run_id="RUN-TEST", work_id=work.work_id, state=RunState.BLOCKED, executor_id="unit",
        adapter="manual", owned_paths=scope, declared_dirty_paths=scope, git_head="1" * 40,
        worktree_path=str(tmp_path / "station"), **timestamps,
    )
    store.list_runs.return_value = (run,)
    store.get_run.return_value = run
    store.get_lease.return_value = LeaseItem(
        run_id=run.run_id, owner_id=run.executor_id, lease_token=PARKED_TOKEN_PREFIX + "unit",
        expires_at=EXPIRY.isoformat(), version=2, updated_at=START.isoformat(),
    )
    park = MissionPark(
        park_id="PARK-TEST", run_id=run.run_id, mission_id=mission.mission_id,
        checkpoint_id="CKPT-TEST", parked_by=run.executor_id, reason="wait", parked_at=START,
    )
    store.get_open_park_for_run.return_value = park
    store.latest_checkpoint.return_value = CheckpointItem(
        checkpoint_id=park.checkpoint_id, run_id=run.run_id, sequence=1, summary="paused",
        git_head=run.git_head, dirty_paths=(), evidence=("park:PARK-TEST", "reason:wait"),
        created_at=START.isoformat(),
    )
    plan = RecoveryPlanService(tmp_path, now=EXPIRY + timedelta(minutes=1))
    plan._store = store
    return query, plan, store


def test_blocked_open_park_does_not_suggest_a_refused_reclaim(paused, tmp_path):
    query, _, store = paused
    with pytest.raises(LeaseHandoverError, match="pm unpark"):
        LeaseHandoverService(tmp_path, store=store)._refuse_parked("RUN-TEST", "reclaim")
    result = query.query(project_id=PID)
    assert result.next_legal_action == "AWAIT_USER_UNPARK"
    assert result.conflicts == result.exit_hints == ()
    assert result.mission.state is MissionState.BLOCKED
    assert result.work.work_id == "WORK-TEST"
    assert result.run.run_id == "RUN-TEST"
    assert result.checkpoint.checkpoint_id == "CKPT-TEST"
    assert "lease_token" not in result.model_dump_json()
    assert not store.unpark_mission.called


def test_plan_for_run_cannot_offer_reclaim_while_paused(paused):
    _, plan, _ = paused
    with pytest.raises(RecoveryPlanError, match="停工"):
        plan.plan(project_id=PID, run_id="RUN-TEST")


@pytest.mark.parametrize("state", [MissionState.BLOCKED, MissionState.PARKED])
@pytest.mark.parametrize("minutes", [1, 31])
def test_open_park_by_explicit_work_and_run_waits_for_owner(paused, state, minutes):
    query, _, store = paused
    mission, = store.list_active_missions.return_value
    store.list_active_missions.return_value = (mission.model_copy(update={"state": state}),)
    query._resume._now = lambda: START + timedelta(minutes=minutes)
    result = query.query(project_id=PID, work_id="WORK-TEST", run_id="RUN-TEST")
    assert result.next_legal_action == "AWAIT_USER_UNPARK"
    assert result.mission.state is state
    assert result.conflicts == ()


def test_closed_park_keeps_the_original_running_work_and_checkpoint(paused):
    # Input after owner recovery, not an unpark operation or an authorization test.
    query, _, store = paused
    mission, = store.list_active_missions.return_value
    run, = store.list_runs.return_value
    store.list_active_missions.return_value = (mission.model_copy(update={"state": MissionState.ACTIVE}),)
    store.list_runs.return_value = (run.model_copy(update={"state": RunState.RUNNING}),)
    store.get_open_park_for_run.return_value = None
    store.get_lease.return_value = store.get_lease.return_value.model_copy(
        update={"lease_token": "unit", "expires_at": (EXPIRY + timedelta(minutes=30)).isoformat()}
    )
    result = query.query(project_id=PID)
    assert result.next_legal_action == "CONTINUE_FROM_CHECKPOINT"
    assert (result.work.work_id, result.run.run_id, result.checkpoint.checkpoint_id) == (
        "WORK-TEST", "RUN-TEST", "CKPT-TEST",
    )


def test_no_open_park_keeps_normal_blocker_and_expiry(paused):
    query, plan, store = paused
    store.get_open_park_for_run.return_value = None
    store.get_lease.return_value = store.get_lease.return_value.model_copy(update={"lease_token": "unit"})
    result = query.query(project_id=PID)
    assert result.conflicts == ("LEASE_EXPIRED",)
    assert result.next_legal_action == "RECLAIM_EXPIRED_RUN"
    assert plan.detect_run_state("RUN-TEST") == "LEASE_EXPIRED"
    query._resume._now = lambda: START + timedelta(minutes=1)
    assert query.query(project_id=PID).next_legal_action == "RESOLVE_MISSION_BLOCKER"


@pytest.mark.parametrize("error", [ContinuityStoreError("unreadable"), ValueError("invalid row")])
def test_unknown_park_does_not_offer_recovery(paused, error):
    query, plan, store = paused
    store.get_open_park_for_run.side_effect = error
    with pytest.raises(ContinuityQueryError):
        query.query(project_id=PID)
    with pytest.raises(RecoveryPlanError):
        plan.plan(project_id=PID, run_id="RUN-TEST")


@pytest.mark.parametrize(
    "field", ["run_id", "mission_id", "checkpoint_id", "parked_by", "missing", "lease", "checkpoint"]
)
def test_disagreeing_park_never_selects_an_action(paused, field):
    query, _, store = paused
    park = store.get_open_park_for_run.return_value
    if field == "lease":
        store.get_lease.return_value = store.get_lease.return_value.model_copy(update={"lease_token": "unit"})
    elif field == "checkpoint":
        store.latest_checkpoint.return_value = None
    else:
        store.get_open_park_for_run.return_value = (
            None if field == "missing" else park.model_copy(update={field: "OTHER"})
        )
    with pytest.raises(ContinuityQueryError):
        query.query(project_id=PID)
