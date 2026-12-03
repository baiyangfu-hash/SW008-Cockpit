"""Read-only planning stage shared by the GUI and the agent CLI."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class HumanProofReadiness(BaseModel):
    """Configuration status only; never proof that an action is authorized."""

    model_config = ConfigDict(frozen=True)

    status: Literal["LEGACY_CONFIRMATION", "PIN_REQUIRED", "BLOCKED"]
    reason: str = ""
    issue: Literal["ENCLOSING_POLICY", "LOCAL_POLICY"] | None = None


class StartClaimReview(BaseModel):
    """A no-retry review, never an execution grant or proof a process is alive."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    operation_id: str
    event_id: str
    action: Literal["REVIEW_UNCONFIRMED_START"] = "REVIEW_UNCONFIRMED_START"
    reason: str = "已记录启动请求，但未确认进程已启动。请先核对，避免重复执行。"


class PlanningWorkflowItem(BaseModel):
    """An existing request, never an approval or an execution grant."""

    model_config = ConfigDict(frozen=True)

    project_id: str
    request_id: str
    objective: str
    revision: int
    plan_hash: str
    acceptance_criteria: tuple[str, ...] = ()
    filing_bound: bool = False
    saved_kind: str = ""
    next_action: Literal["PREPARE_SCOPE", "AWAIT_HUMAN_SCOPE_REVIEW", "RESTORE_APPROVAL_POLICY", "LOCAL_DRAFT_ONLY"]
    actor: Literal["agent", "human", "maintainer"]
    # An entry point for discovery, not a runnable command or an authorization.
    command_help: tuple[str, ...] = ()

    def with_readiness(self, proof: HumanProofReadiness) -> PlanningWorkflowItem:
        """The saved revision stays intact while its approval environment is unavailable."""
        if proof.status == "BLOCKED" and self.next_action == "AWAIT_HUMAN_SCOPE_REVIEW":
            return self.model_copy(update={"next_action": "RESTORE_APPROVAL_POLICY", "actor": "maintainer"})
        return self
