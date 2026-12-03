"""Resume the phase recorded by the same Run's last park event."""

from contextlib import closing
import sqlite3

import pytest

from auto_pm.contracts.continuity import RunState
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError, _DDL


@pytest.mark.parametrize(
    ("before", "after"),
    [(RunState.VERIFYING, RunState.VERIFYING), (RunState.RUNNING, RunState.RUNNING),
     (RunState.BLOCKED, RunState.RUNNING)],
)
def test_park_event_restores_only_its_own_run_and_checkpoint(before, after):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(_DDL)
        payload = {
            "schema_version": "run-parked.v1", "run_id": "RUN-TEST", "park_id": "PARK-TEST",
            "from_state": before.value, "new_state": "BLOCKED", "result_version": 4,
        }
        ContinuityStore._append_event(
            conn, "RUN-TEST", "RUN_PARKED", payload, "park#run", "2026-12-03T00:00:00Z",
            aggregate_type="run",
        )
        identity = {"run_id": "RUN-TEST", "run_version": 4, "park_id": "PARK-TEST"}
        assert ContinuityStore._state_after_unpark(conn, **identity) is after
        for wrong in ({"park_id": "PARK-OLD"}, {"run_id": "RUN-OTHER"}, {"run_version": 5}):
            with pytest.raises(ContinuityStoreError, match="搁着事件"):
                ContinuityStore._state_after_unpark(conn, **(identity | wrong))
        conn.execute("UPDATE events SET event_hash='corrupt'")
        with pytest.raises(ContinuityStoreError, match="事件 hash"):
            ContinuityStore._state_after_unpark(conn, **identity)
