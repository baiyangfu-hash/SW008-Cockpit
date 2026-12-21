"""Read-only presentation contracts for the user-facing PM cockpit.

The cockpit deliberately projects only decision-ready information.  It is not
an alternate workflow store and it never carries execution lease credentials.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from auto_pm.contracts.execution_adapter import (
    ExecutionActivityStage,
    ExecutionFailureCode,
)
from auto_pm.contracts.planning_workflow import PlanningWorkflowItem, ScopeApprovalStage


class CockpitUserAction(StrEnum):
    """The small, user-visible action set exposed by the boss cockpit."""

    NONE = "NONE"
    CONFIRM_START = "CONFIRM_START"
    CONFIRM_ACCEPTANCE = "CONFIRM_ACCEPTANCE"
    REVIEW_ESCALATION = "REVIEW_ESCALATION"
    RETRY_SYNC = "RETRY_SYNC"


class PmCockpitCompletionState(StrEnum):
    """Whether the accepted work has really been closed and synchronised."""

    NOT_STARTED = "NOT_STARTED"
    PENDING_SYNC = "PENDING_SYNC"
    COMPLETED = "COMPLETED"


class PmCockpitCompletion(BaseModel):
    """Secret-free outcome of one closure attempt; messages are fixed sentences."""

    model_config = ConfigDict(frozen=True)

    mission_id: str = Field(min_length=1)
    state: PmCockpitCompletionState
    message: str = Field(default="", max_length=200)


class PmCockpitEvidenceCurrency(StrEnum):
    """Whether the newest verification evidence still matches the current content."""

    CURRENT = "CURRENT"
    NOT_CURRENT = "NOT_CURRENT"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class PmCockpitResumeState(StrEnum):
    """Where a re-opened cockpit finds the selected project's task."""

    NO_ACTIVE_WORK = "NO_ACTIVE_WORK"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    MONITORING = "MONITORING"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class PmCockpitFocus(BaseModel):
    """The one Mission, root Work and Run the cockpit currently points at."""

    model_config = ConfigDict(frozen=True)

    mission_id: str = ""
    work_id: str = ""
    run_id: str = ""
    run_state: str = ""


class PmCockpitResume(BaseModel):
    """The only next step the service considers legal, with a fixed reason."""

    model_config = ConfigDict(frozen=True)

    state: PmCockpitResumeState = PmCockpitResumeState.NO_ACTIVE_WORK
    user_action: CockpitUserAction = CockpitUserAction.NONE
    reason: str = Field(default="", max_length=200)


class PmCockpitProjectCard(BaseModel):
    """One concise project status card containing the nine requested fields."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["pm-cockpit-project-card.v1"] = "pm-cockpit-project-card.v1"
    project_id: str = Field(min_length=1)
    project_name: str = Field(min_length=1)
    mission_id: str = ""
    mission: str
    milestone: str
    progress: str
    blocked: bool
    verification: str
    risk: str
    current_owner: str
    next_user_action: str
    user_action: CockpitUserAction = CockpitUserAction.NONE
    acceptance_pin_required: bool = False
    needs_policy_repair: bool = False
    completion_state: PmCockpitCompletionState = PmCockpitCompletionState.NOT_STARTED
    completion_note: str = Field(default="", max_length=200)


class PmCockpitWorkNode(BaseModel):
    """A non-secret node in the evidence drawer's Work Graph."""

    model_config = ConfigDict(frozen=True)

    work_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    state: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    runs: tuple[str, ...] = ()


class PmCockpitCheckpointEvidence(BaseModel):
    """Immutable verification evidence safe to show to the final decision maker."""

    model_config = ConfigDict(frozen=True)

    checkpoint_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    evidence: tuple[str, ...]
    created_at: str = Field(min_length=1)
    run_id: str = ""
    is_current_run: bool = False


class PmCockpitEvidence(BaseModel):
    """Bounded provenance for a project card; never includes lease data."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["pm-cockpit-evidence.v1"] = "pm-cockpit-evidence.v1"
    project_id: str = Field(min_length=1)
    decision_id: str = ""
    change_id: str = ""
    read_set: tuple[str, ...]
    work_graph: tuple[PmCockpitWorkNode, ...]
    checkpoints: tuple[PmCockpitCheckpointEvidence, ...]
    verification_evidence: tuple[str, ...]
    status_note: str
    focus: PmCockpitFocus = PmCockpitFocus()
    evidence_currency: PmCockpitEvidenceCurrency = PmCockpitEvidenceCurrency.NOT_APPLICABLE
    evidence_currency_reason: str = Field(default="", max_length=200)
    resume: PmCockpitResume = PmCockpitResume()


class PmCockpitActivity(BaseModel):
    """One secret-free canonical activity for the currently selected Mission."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["pm-cockpit-activity.v1"] = "pm-cockpit-activity.v1"
    project_id: str = Field(min_length=1)
    mission_id: str = Field(min_length=1)
    work_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    operation_id: str = ""
    stage: ExecutionActivityStage
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    occurred_at: str = Field(min_length=1)
    tone: Literal["default", "success", "warning", "error"] = "default"
    failure_code: ExecutionFailureCode | None = None


class PmCockpitPendingScopeCard(BaseModel):
    """One persisted scope card waiting for the user's single approval; secret-free."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["pm-cockpit-pending-scope-card.v1"] = "pm-cockpit-pending-scope-card.v1"
    project_id: str = Field(min_length=1)
    project_name: str = Field(min_length=1)
    approval_stage: ScopeApprovalStage = ScopeApprovalStage.AWAITING_REVIEW
    request_id: str = Field(min_length=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    spec_content_sha256: tuple[tuple[str, str], ...] = ()
    revision: int = Field(ge=1)
    objective: str = Field(min_length=1)
    acceptance_criteria: tuple[str, ...]
    scope_paths: tuple[str, ...]
    risks: tuple[str, ...]
    non_goals: tuple[str, ...]
    executor: str = Field(min_length=1)
    allowed_providers: tuple[str, ...] = ()
    prerequisite_work_ids: tuple[str, ...] = ()
    submitted_by: str = Field(min_length=1)
    submitted_at: str = Field(min_length=1)
    approver: str = ""
    can_approve: bool
    approval_pin_required: bool = False
    needs_policy_repair: bool = False
    approve_blocked_reason: str = Field(default="", max_length=200)
    claim_notice: str = ""

    @model_validator(mode="after")
    def _reason_matches_the_decision(self) -> PmCockpitPendingScopeCard:
        if self.can_approve == bool(self.approve_blocked_reason):
            raise ValueError("a blocked card needs a reason and an approvable card must have none")
        return self


class PmCockpitBoardCard(BaseModel):
    """One card on the project board; immutable identity and version accompany a focus request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    title: str
    state_label: str
    note: str = ""
    stale: bool = False
    version: int = 0
    can_focus: bool = False
    acceptance_pending: bool = False
    can_accept: bool = False
    acceptance_pin_required: bool = False
    workstation_status: str = ""
    run_id: str = ""
    workstation_path: str = ""
    workstation_branch: str = ""
    workstation_owner: str = ""


class PmCockpitMissionBoard(BaseModel):
    """A project's cards in the columns 在干 / 等你 / 搁着 / 已关; a pending manual ticket may be selected by its owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["pm-cockpit-mission-board.v1"] = "pm-cockpit-mission-board.v1"
    project_id: str
    project_name: str
    desk_providers: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    open_count: int = Field(ge=0)
    open_limit: int = Field(ge=1)
    active: tuple[PmCockpitBoardCard, ...] = ()
    waiting: tuple[PmCockpitBoardCard, ...] = ()
    parked: tuple[PmCockpitBoardCard, ...] = ()
    closed: tuple[PmCockpitBoardCard, ...] = ()
    closed_hidden: int = Field(default=0, ge=0)


class PmCockpitSnapshot(BaseModel):
    """A single immutable response for the safe default cockpit screen."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["pm-cockpit-snapshot.v1"] = "pm-cockpit-snapshot.v1"
    projects: tuple[PmCockpitProjectCard, ...]
    activities: tuple[PmCockpitActivity, ...] = ()
    pending_cards: tuple[PmCockpitPendingScopeCard, ...] = ()
    planning_workflow: tuple[PlanningWorkflowItem, ...] = ()
    boards: tuple[PmCockpitMissionBoard, ...] = ()
    notices: tuple[str, ...] = ()
