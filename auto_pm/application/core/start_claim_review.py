"""Read-only recognition of a durable launch claim without a confirmed start."""
from __future__ import annotations

from collections.abc import Sequence

from auto_pm.contracts.execution_adapter import ExecutionActivity
from auto_pm.contracts.planning_workflow import StartClaimReview


def unconfirmed_start_claim(activities: Sequence[ExecutionActivity]) -> StartClaimReview | None:
    """A claim is evidence against retrying, not evidence that the worker started."""
    if any(item.event_type == "RUN_STARTED" for item in activities):
        return None
    claim = next((item for item in activities if item.event_type == "EXECUTION_START_CLAIMED"), None)
    if claim is None:
        return None
    return StartClaimReview(run_id=claim.run_id, operation_id=claim.operation_id, event_id=claim.event_id)
