"""Platform-neutral contracts for one approved business mission."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, field_validator, model_serializer, model_validator

from auto_pm.contracts.continuity import WorkKind
from auto_pm.contracts.desk_grant import omit_empty_desk_fields, validate_desk_grant
from auto_pm.contracts.execution_adapter import ExecutionAdapterKind, WorktreeMode
from auto_pm.contracts.user_evidence import user_evidence_problem as user_evidence_problem


class RestrictedAction(StrEnum):
    """External or irreversible actions that an envelope can explicitly forbid."""

    EXTERNAL_COMMUNICATION = "EXTERNAL_COMMUNICATION"
    PRODUCTION_DEPLOYMENT = "PRODUCTION_DEPLOYMENT"
    HARDWARE_OR_CONTROLLER_WRITE = "HARDWARE_OR_CONTROLLER_WRITE"
    CREDENTIAL_OR_PERMISSION_CHANGE = "CREDENTIAL_OR_PERMISSION_CHANGE"
    DATA_DELETION = "DATA_DELETION"
    HISTORY_REWRITE = "HISTORY_REWRITE"
    PURCHASE_OR_FINANCIAL_COMMITMENT = "PURCHASE_OR_FINANCIAL_COMMITMENT"


class EscalationTrigger(StrEnum):
    """Conditions that require renewed user authority."""

    SCOPE_EXIT = "SCOPE_EXIT"
    ACCEPTANCE_CRITERIA_CHANGE = "ACCEPTANCE_CRITERIA_CHANGE"
    AUTHORIZATION_CONFLICT = "AUTHORIZATION_CONFLICT"
    AUTHORITY_EXPIRED = "AUTHORITY_EXPIRED"
    PHYSICAL_OR_SAFETY_DECISION = "PHYSICAL_OR_SAFETY_DECISION"
    EXTERNAL_ACTION = "EXTERNAL_ACTION"
    IRREVERSIBLE_ACTION = "IRREVERSIBLE_ACTION"


_ALL_RESTRICTED_ACTIONS = frozenset(RestrictedAction)
_REQUIRED_ESCALATIONS = frozenset(EscalationTrigger)


# TD-071 decision 2: a project may hold this many open cards; the next one needs the user's word.
OPEN_MISSION_SOFT_LIMIT: Final = 8
# A card parked for longer than this is flagged on the board.
PARKED_STALE_DAYS: Final = 7


class MissionState(StrEnum):
    """Lifecycle state of a recoverable business mission."""

    DRAFT = "DRAFT"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    ACTIVE = "ACTIVE"
    BLOCKED = "BLOCKED"
    PARKED = "PARKED"
    ACCEPTANCE_PENDING = "ACCEPTANCE_PENDING"
    ACCEPTED = "ACCEPTED"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"


_ROOT_WORK_REQUIRED_STATES = frozenset(
    {
        MissionState.ACTIVE,
        MissionState.BLOCKED,
        MissionState.PARKED,
        MissionState.ACCEPTANCE_PENDING,
        MissionState.ACCEPTED,
        MissionState.CLOSED,
    }
)
# Parking is a safe stop like blocking: a Mission may still be put down after its authority expired (TD-071).
# Cancelling is one too (D-109 ``pm retire``): an old card whose authority ran out must still be closable.
_SAFE_STOP_STATES = frozenset({MissionState.BLOCKED, MissionState.PARKED, MissionState.CANCELLED})

# The user's own words (one shared rule with the planning approval): parking, unparking, switching and admission
# releases all use it.  ``user_evidence_problem`` is re-exported from here for its existing callers.


class InternalRoutingPolicy(BaseModel):
    """Bounded authority for internal replanning; all capabilities default to denied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allow_reschedule: bool = False
    allow_execution_branch_changes: bool = False
    allow_business_line_reroute: bool = False
    allowed_execution_adapters: frozenset[ExecutionAdapterKind] = Field(default_factory=frozenset)
    approved_model: str = ""
    allowed_providers: tuple[str, ...] = ()
    prerequisite_work_ids: tuple[str, ...] = ()
    required_worktree_mode: WorktreeMode = WorktreeMode.CURRENT
    declared_dirty_paths: tuple[str, ...] = ()
    max_parallel_runs: int = Field(default=1, ge=1, le=8)
    max_auto_repair_attempts: int = Field(default=0, ge=0, le=100)
    max_auto_repair_seconds: int = Field(default=0, ge=0, le=86_400)
    same_subject_project_only: Literal[True] = True
    within_scope_paths_only: Literal[True] = True

    @model_serializer(mode="wrap")
    def _serialize_routing(self, handler: SerializerFunctionWrapHandler) -> Any:
        return omit_empty_desk_fields(handler(self))

    @property
    def auto_repair_enabled(self) -> bool:
        """Return true only for an explicitly bounded retry budget."""
        return self.max_auto_repair_attempts > 0 and self.max_auto_repair_seconds > 0

    @model_validator(mode="after")
    def _validate_repair_budget(self) -> Self:
        validate_desk_grant(self.allowed_providers, self.prerequisite_work_ids)
        if self.allowed_providers and (
            self.allowed_execution_adapters != {ExecutionAdapterKind.MANUAL} or self.approved_model != "manual"
            or self.required_worktree_mode != WorktreeMode.ISOLATED
        ):
            raise ValueError("指定主办的工单必须在隔离工位通过 manual 领取")
        if bool(self.max_auto_repair_attempts) != bool(self.max_auto_repair_seconds):
            raise ValueError("auto repair attempts and seconds must be enabled together")
        if self.approved_model and (
            self.approved_model != self.approved_model.strip()
            or any(not character.isprintable() for character in self.approved_model)
        ):
            raise ValueError("approved_model must be canonical printable text")
        normalized: list[str] = []
        for raw in self.declared_dirty_paths:
            if "\\" in raw:
                raise ValueError("declared_dirty_paths must use forward slashes")
            path = PurePosixPath(raw)
            if path.is_absolute() or ".." in path.parts or str(path) in {"", "."}:
                raise ValueError(f"invalid declared dirty path: {raw}")
            value = path.as_posix()
            if value in normalized:
                raise ValueError(f"duplicate declared dirty path: {value}")
            normalized.append(value)
        if tuple(normalized) != self.declared_dirty_paths:
            raise ValueError("declared_dirty_paths must be canonical")
        return self


class AuthorityAudit(BaseModel):
    """Immutable approval and provenance fields for an authority envelope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    created_by: str = Field(min_length=1)
    created_at: AwareDatetime
    approved_by: str = Field(min_length=1)
    approved_at: AwareDatetime
    source_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class AuthorityEnvelope(BaseModel):
    """Explicit authority granted by CHG and Decision records for one subject project."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["authority-envelope.v1"] = "authority-envelope.v1"
    envelope_id: str = Field(min_length=1)
    subject_project_id: str = Field(min_length=1)
    change_id: str = Field(pattern=r"^CHG-[A-Z0-9-]+$")
    decision_id: str = Field(pattern=r"^DEC-[A-Z0-9-]+$")
    authorization_source: Literal["CHG_DECISION"] = "CHG_DECISION"
    scope_paths: tuple[str, ...]
    allowed_child_work_kinds: frozenset[WorkKind] = Field(default_factory=frozenset)
    routing: InternalRoutingPolicy = Field(default_factory=InternalRoutingPolicy)
    forbidden_actions: frozenset[RestrictedAction] = Field(
        default_factory=lambda: _ALL_RESTRICTED_ACTIONS
    )
    escalation_triggers: frozenset[EscalationTrigger] = Field(
        default_factory=lambda: _REQUIRED_ESCALATIONS
    )
    valid_from: AwareDatetime
    expires_at: AwareDatetime
    version: int = Field(default=1, ge=1)
    audit: AuthorityAudit

    @field_validator("scope_paths")
    @classmethod
    def _validate_scope_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for raw in paths:
            if "\\" in raw:
                raise ValueError("scope_paths must use platform-neutral forward slashes")
            path = PurePosixPath(raw)
            if path.is_absolute() or ".." in path.parts or str(path) in {"", "."}:
                raise ValueError(f"invalid scope path: {raw}")
            value = path.as_posix()
            if value in normalized:
                raise ValueError(f"duplicate scope path: {value}")
            normalized.append(value)
        if not normalized:
            raise ValueError("scope_paths must not be empty")
        return tuple(normalized)

    @model_validator(mode="after")
    def _validate_fail_closed_boundaries(self) -> Self:
        if self.expires_at <= self.valid_from:
            raise ValueError("expires_at must be later than valid_from")
        if not _ALL_RESTRICTED_ACTIONS.issubset(self.forbidden_actions):
            raise ValueError("all external and irreversible actions must remain forbidden")
        if not _REQUIRED_ESCALATIONS.issubset(self.escalation_triggers):
            raise ValueError("all fail-closed escalation triggers are required")
        if (
            self.routing.allow_execution_branch_changes
            or self.routing.allow_business_line_reroute
        ) and not self.allowed_child_work_kinds:
            raise ValueError("branch changes and rerouting require allowed child Work kinds")
        if self.routing.auto_repair_enabled and WorkKind.BUG not in self.allowed_child_work_kinds:
            raise ValueError("auto repair requires BUG in allowed child Work kinds")
        return self


class Mission(BaseModel):
    """One user-approved business objective governed by an authority envelope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["mission.v1"] = "mission.v1"
    mission_id: str = Field(min_length=1)
    subject_project_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    objective: str = Field(min_length=1)
    state: MissionState = MissionState.DRAFT
    root_work_id: str | None = Field(default=None, pattern=r"^WORK-[A-Z0-9-]+$")
    acceptance_criteria: tuple[str, ...]
    authority: AuthorityEnvelope
    version: int = Field(default=1, ge=1)
    created_by: str = Field(min_length=1)
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @field_validator("acceptance_criteria")
    @classmethod
    def _validate_acceptance_criteria(cls, criteria: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in criteria if item.strip())
        if not cleaned or len(cleaned) != len(criteria) or len(set(cleaned)) != len(cleaned):
            raise ValueError("acceptance_criteria must be non-empty, unique, and explicit")
        return cleaned

    @model_validator(mode="after")
    def _match_subject_and_time(self) -> Self:
        if self.subject_project_id != self.authority.subject_project_id:
            raise ValueError("Mission and AuthorityEnvelope subject_project_id must match")
        created_at = datetime.fromisoformat(self.created_at.isoformat())
        updated_at = datetime.fromisoformat(self.updated_at.isoformat())
        if created_at > updated_at:
            raise ValueError("Mission created_at must not be later than updated_at")
        if created_at < self.authority.valid_from or created_at > self.authority.expires_at:
            raise ValueError("Mission timestamps must be inside the authority validity window")
        if updated_at < self.authority.valid_from or (
            updated_at > self.authority.expires_at and self.state not in _SAFE_STOP_STATES
        ):
            raise ValueError("Mission timestamps must be inside the authority validity window")
        if self.state in _ROOT_WORK_REQUIRED_STATES and self.root_work_id is None:
            raise ValueError("ACTIVE and later non-cancelled Mission states require root_work_id")
        return self


class MissionPark(BaseModel):
    """One "put down for now" record of a Mission's Run (TD-071); open while ``unparked_at`` is empty."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["mission-park.v1"] = "mission-park.v1"
    park_id: str = Field(pattern=r"^PARK-[A-Z0-9-]+$")
    run_id: str = Field(min_length=1)
    mission_id: str = Field(min_length=1)
    checkpoint_id: str = Field(min_length=1)
    parked_by: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    parked_at: AwareDatetime
    unparked_at: AwareDatetime | None = None
    unparked_by: str | None = None

    @model_validator(mode="after")
    def _closed_together(self) -> Self:
        if (self.unparked_at is None) != (self.unparked_by is None):
            raise ValueError("unparked_at and unparked_by must be set together")
        return self


class MissionBoardColumn(StrEnum):
    """The four columns the user sees (TD-071 design 3.1)."""

    ACTIVE = "ACTIVE"  # 在干
    WAITING = "WAITING"  # 等你
    PARKED = "PARKED"  # 搁着
    CLOSED = "CLOSED"  # 已关


BOARD_COLUMN_BY_STATE: dict[MissionState, MissionBoardColumn] = {
    MissionState.ACTIVE: MissionBoardColumn.ACTIVE,
    MissionState.DRAFT: MissionBoardColumn.WAITING,
    MissionState.AWAITING_APPROVAL: MissionBoardColumn.WAITING,
    MissionState.BLOCKED: MissionBoardColumn.WAITING,
    MissionState.ACCEPTANCE_PENDING: MissionBoardColumn.WAITING,
    MissionState.PARKED: MissionBoardColumn.PARKED,
    MissionState.ACCEPTED: MissionBoardColumn.CLOSED,
    MissionState.CLOSED: MissionBoardColumn.CLOSED,
    MissionState.CANCELLED: MissionBoardColumn.CLOSED,
}


class ParkedMission(BaseModel):
    """A parked Mission together with its open park record and the summary of its park checkpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mission: Mission
    park: MissionPark
    checkpoint_summary: str


class MissionBoard(BaseModel):
    """All Missions of one project grouped into the four columns; parked ones newest first."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["mission-board.v1"] = "mission-board.v1"
    subject_project_id: str = Field(min_length=1)
    active: tuple[Mission, ...] = ()
    waiting: tuple[Mission, ...] = ()
    parked: tuple[ParkedMission, ...] = ()
    closed: tuple[Mission, ...] = ()
    # Closed Missions that were counted but not read (a board read with a closed limit).
    closed_hidden: int = Field(default=0, ge=0)

    @property
    def open_count(self) -> int:
        """Missions that count against the per-project open limit (everything not closed)."""
        return len(self.active) + len(self.waiting) + len(self.parked)
