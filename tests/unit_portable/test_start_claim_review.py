from datetime import UTC, datetime

from auto_pm.application.core.start_claim_review import unconfirmed_start_claim
from auto_pm.contracts.execution_adapter import ExecutionActivity, ExecutionActivityStage


def _activity(event_type: str, stage: ExecutionActivityStage) -> ExecutionActivity:
    return ExecutionActivity(
        event_id=f"TEST-{event_type}", run_id="RUN-TEST", operation_id="OP-TEST",
        event_type=event_type, stage=stage, occurred_at=datetime(2026, 12, 2, tzinfo=UTC),
        event_hash="0" * 64,
    )


def test_claim_does_not_mean_started_or_retryable() -> None:
    created = _activity("RUN_CREATED", ExecutionActivityStage.READY)
    claim = _activity("EXECUTION_START_CLAIMED", ExecutionActivityStage.STARTING)
    started = _activity("RUN_STARTED", ExecutionActivityStage.RUNNING)
    assert unconfirmed_start_claim((created,)) is None
    review = unconfirmed_start_claim((created, claim))
    assert review is not None
    assert (review.run_id, review.operation_id) == ("RUN-TEST", "OP-TEST")
    assert review.action == "REVIEW_UNCONFIRMED_START"
    assert unconfirmed_start_claim((created, claim, started)) is None
