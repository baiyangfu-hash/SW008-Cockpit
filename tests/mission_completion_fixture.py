"""Synthetic accepted lineage for checking receipt replay with the actual C05/C08 store."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from auto_pm.application.core.mission_service import MissionService
from auto_pm.contracts.mission import AuthorityEnvelope, MissionState
from auto_pm.infrastructure.continuity_store import ContinuityStore

PROJECT_ID = "SW-2099-905"
MISSION_ID = "MISSION-REPLAY-905"


def seed_completed_mission(root: Path) -> str:
    """Seed prior work in the caller's disposable Git root, then accept & finalize once."""
    service = MissionService(root)
    service.initialize("synthetic-replay")
    store = ContinuityStore(root)
    now = datetime.now(UTC)
    timestamp = now.isoformat()
    expiry = (now + timedelta(days=1)).isoformat()
    work, run = "WORK-905", "RUN-905"
    checkpoint = "CHECKPOINT-905"
    authority = AuthorityEnvelope.model_validate({
        "envelope_id": "SYNTHETIC-905", "subject_project_id": PROJECT_ID,
        "decision_id": "DEC-905", "change_id": "CHG-905", "scope_paths": ["sample.txt"],
        "valid_from": now - timedelta(days=1), "expires_at": expiry,
        "audit": {"created_by": "fixture", "created_at": now, "approved_by": "fixture",
                  "approved_at": now, "source_fingerprint": "sha256:" + "0" * 64},
    })
    mission = service.create(mission_id=MISSION_ID, subject_project_id=PROJECT_ID, title="合成验收复核",
                             objective="复核同一份收口回执", acceptance_criteria=["有收口回执"], authority=authority,
                             created_by="fixture", idempotency_key="synthetic-mission")
    # Model a stored verification checkpoint. All subsequent acceptance/closure events use production writers.
    with closing(sqlite3.connect(store.db_path)) as db, db:
        db.execute("""INSERT INTO work_items
            (work_id, subject_project_id, kind, title, state, owner, read_only, authorization_ref,
             scope_json,scope_hash,source_fingerprint,version,created_at,updated_at)
            VALUES (?,?,'WBS','合成任务','IN_PROGRESS','fixture',0,?,'["sample.txt"]','scope','fixture',1,?,?)""",
                   (work, PROJECT_ID, authority.decision_id, timestamp, timestamp))
        db.execute("""INSERT INTO run_items
            (run_id,work_id,state,executor_id,adapter,owned_paths_json,declared_dirty_paths_json,git_head,
             worktree_path,version,created_at,updated_at)
            VALUES (?,?,'VERIFYING','fixture','local','["sample.txt"]','[]',?,?,1,?,?)""",
                   (run, work, "a" * 40, str(root), timestamp, timestamp))
        db.execute("INSERT INTO checkpoints VALUES (?,?,1,'合成验证',?,'[]','[\"synthetic-pass\"]',?)",
                   (checkpoint, run, "a" * 40, timestamp))
        db.execute("INSERT INTO execution_leases VALUES (?, 'fixture', 'synthetic-lease', ?, 1, ?)",
                   (run, expiry, timestamp))
        db.execute("UPDATE mission_items SET state='ACCEPTANCE_PENDING', root_work_id=? WHERE mission_id=?",
                   (work, mission.mission_id))
    service.transition(mission_id=mission.mission_id, expected_version=mission.version,
                       new_state=MissionState.ACCEPTED, root_work_id=work, idempotency_key="synthetic-accept",
                       acceptance_evidence="user-confirmation:synthetic-fixture")
    stamp = datetime.now(UTC).isoformat()
    prepared = store.prepare_closure(mission.mission_id, "synthetic-prepare", stamp)
    closure_id = prepared["closure"]["closure_id"]
    store.finalize_closure(closure_id, {"closure_id": closure_id, "change_id": authority.change_id,
                                         "state": "PROJECTED", "pending_reason": None}, "synthetic-close", stamp)
    return mission.mission_id
