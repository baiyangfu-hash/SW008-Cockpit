import sqlite3
import subprocess

import pytest
from mission_completion_fixture import PROJECT_ID, seed_completed_mission

from auto_pm.application.core.pm_cockpit_service import PmCockpitError, PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_saga_service import PmClosureSagaCoordinator
from auto_pm.contracts.pm_cockpit import PmCockpitCompletionState
from auto_pm.domain.change.generator import ChgGenerator
from auto_pm.domain.change.status_journal import TABLE, transition_transaction
from auto_pm.domain.models.change import ChangeRequest
from auto_pm.infrastructure.continuity_store import ContinuityStore


def test_completed_mission_reuses_receipt_and_incomplete_record_stays_unverified(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    mission_id = seed_completed_mission(tmp_path)
    cockpit, facade = PmCockpitService(tmp_path), PmFacadeService(tmp_path)
    store = ContinuityStore(tmp_path)
    with sqlite3.connect(store.db_path) as db:
        def events():
            return db.execute("SELECT event_id, event_hash FROM events ORDER BY rowid").fetchall()

        before = events()
        receipt = store.completed_closure_receipt(mission_id)
        for _ in range(2):
            accepted = facade.accept(mission_id)
            closed, _ = cockpit.close_accepted_with_reason(mission_id)
            assert accepted.next_actions == ()
            assert receipt["closure_id"] in accepted.summary and receipt["closure_id"] in closed.message
            assert cockpit._completion(store.get_mission(mission_id))[0] == PmCockpitCompletionState.COMPLETED
        assert events() == before

        db.execute("DELETE FROM events WHERE event_type='CLOSURE_COMPLETED'")
        db.commit()
        before = events()
        with pytest.raises(PmFacadeError, match="收口回执"):
            facade.accept(mission_id)
        with pytest.raises(PmCockpitError, match="收口回执"):
            cockpit.close_accepted(mission_id)
        state, why = cockpit._completion(store.get_mission(mission_id))
        assert state == PmCockpitCompletionState.UNVERIFIED and "PM" in why
        assert events() == before

        db.execute("UPDATE mission_items SET state='ACTIVE' WHERE mission_id=?", (mission_id,))
        db.commit()
        with pytest.raises(PmFacadeError, match="验收门"):
            facade.accept(mission_id)
        with pytest.raises(PmCockpitError, match="尚未验收"):
            cockpit.close_accepted(mission_id)
        assert events() == before


def test_saga_replay_after_file_update_before_step_checkpoint(tmp_path):
    change_id = "CHG-SCPT-2099-905"
    path = tmp_path / f"{change_id}.md"
    change = ChangeRequest(change_number=change_id, project_id=PROJECT_ID, project_name="合成",
                           domain="SCPT", business_nature="REQ", applicant="测试员", status="accepting")
    path.write_text(ChgGenerator().render(change), encoding="utf-8")
    saga = PmClosureSagaCoordinator(tmp_path)
    request = {"project_id": PROJECT_ID, "change_id": change_id, "executor_id": "synthetic"}
    for _ in range(2):
        # Resume the same journal step without its last checkpoint, as after interruption.
        saga._step_chg_transitioned({"request_id": "REQ-synthetic"}, request)
        with transition_transaction(tmp_path, existing_only=True) as conn:
            assert conn.execute(f"SELECT from_status,to_status FROM {TABLE}").fetchall() == [("accepting", "completed")]
