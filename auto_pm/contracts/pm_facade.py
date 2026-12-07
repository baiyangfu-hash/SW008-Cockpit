"""Stable, user-facing cards emitted by the PM Facade."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from auto_pm.contracts.desk_grant import omit_empty_desk_fields, validate_desk_grant
from auto_pm.contracts.execution_adapter import ExecutionAdapterKind, WorktreeMode
from auto_pm.contracts.intake import IntakeClassification
from auto_pm.contracts.mission import MissionState
from auto_pm.contracts.plan_checklist import PlanChecklist
from auto_pm.contracts.planning_workflow import ScopeApprovalStage


class PmIntent(BaseModel):
    """Immutable, serializable user intent submitted to the PM Facade."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_project_id: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    request_id: str

    @field_validator("subject_project_id", "objective", "request_id")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("required intent text must not be blank")
        return cleaned

    @field_validator("acceptance_criteria")
    @classmethod
    def _validate_acceptance_criteria(cls, criteria: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in criteria)
        if not cleaned or any(not item for item in cleaned) or len(set(cleaned)) != len(cleaned):
            raise ValueError("acceptance_criteria must be non-empty, unique, and explicit")
        return cleaned


class PlanningDraftState(StrEnum):
    """A pre-authorization plan is deliberately outside Mission execution states."""

    PRE_AUTH = "PRE_AUTH"


class PlanningDraft(BaseModel):
    """Immutable, non-executable plan derived from a validated user intent.

    A PlanningDraft is intentionally not a Mission: it has no AuthorityEnvelope,
    CHG, Decision, Work, Run, or execution state. P03 persists this request-keyed
    contract; only P08 may materialize an authorized Mission.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["planning-draft.v1"] = "planning-draft.v1"
    request_id: str
    subject_project_id: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    input_fingerprint: str
    state: Literal[PlanningDraftState.PRE_AUTH] = PlanningDraftState.PRE_AUTH

    @classmethod
    def from_intent(cls, intent: PmIntent) -> PlanningDraft:
        """Build the only valid pre-authorization representation of an intent."""

        return cls(
            request_id=intent.request_id,
            subject_project_id=intent.subject_project_id,
            objective=intent.objective,
            acceptance_criteria=intent.acceptance_criteria,
            input_fingerprint=cls.fingerprint_for(intent),
        )

    @staticmethod
    def fingerprint_for(intent: PmIntent) -> str:
        """Return a canonical content hash used by P03 replay protection."""

        payload = json.dumps(
            intent.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @model_validator(mode="after")
    def _validate_intent_fingerprint(self) -> PlanningDraft:
        intent = PmIntent(
            request_id=self.request_id,
            subject_project_id=self.subject_project_id,
            objective=self.objective,
            acceptance_criteria=self.acceptance_criteria,
        )
        if self.input_fingerprint != self.fingerprint_for(intent):
            raise ValueError("input_fingerprint must match the immutable intent payload")
        return self


class PlanningExecutionGrant(BaseModel):
    """Exact provider-neutral grant approved as part of a planning card."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    adapter: ExecutionAdapterKind
    approved_model: str
    allowed_providers: tuple[str, ...] = ()
    prerequisite_work_ids: tuple[str, ...] = ()
    required_worktree_mode: Literal[WorktreeMode.ISOLATED] = WorktreeMode.ISOLATED
    declared_dirty_paths: tuple[str, ...] = ()
    plan_checklist: PlanChecklist | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_checklist(self, handler: SerializerFunctionWrapHandler) -> Any:
        # Cards approved before the poka-yoke keep byte-identical hashes and metadata.
        data = handler(self)
        if self.plan_checklist is None and isinstance(data, dict):
            data.pop("plan_checklist", None)
        return omit_empty_desk_fields(data)

    @model_validator(mode="after")
    def _validate_desk(self) -> PlanningExecutionGrant:
        validate_desk_grant(self.allowed_providers, self.prerequisite_work_ids)
        if self.allowed_providers and (self.adapter != ExecutionAdapterKind.MANUAL or self.approved_model != "manual"):
            raise ValueError("指定主办的可领工单必须使用 manual 适配器和 manual 模式")
        return self

    @field_validator("approved_model")
    @classmethod
    def _validate_approved_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or cleaned != value or any(not item.isprintable() for item in value):
            raise ValueError("approved_model must be canonical printable text")
        return cleaned

    @field_validator("declared_dirty_paths")
    @classmethod
    def _validate_declared_dirty_paths(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any("\\" in value for value in values):
            raise ValueError("declared_dirty_paths must use forward slashes")
        cleaned = tuple(value.strip() for value in values)
        if any(not value or value.startswith("/") or ".." in value.split("/") for value in cleaned):
            raise ValueError("declared_dirty_paths must be safe workspace-relative paths")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("declared_dirty_paths must be unique")
        return cleaned


def canonical_plan_path(raw: str) -> str:
    """The one spelling of a plan path: trimmed, no trailing or doubled slash, no ``./``.

    ``pm plan`` keeps scope and declared paths as typed, but ``approve`` later builds the Mission authority,
    which demands the canonical spelling for declared paths (D-103). Normalising both at plan time makes the two
    rules agree. Anything unsafe (blank, backslash, wildcard, absolute, ``..``, ``.``) is returned unchanged so the
    existing validators refuse it with their own message.
    """

    text = raw.strip()
    if not text or "\\" in text or "*" in text:
        return text
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or str(path) == ".":
        return text
    return path.as_posix()


def canonical_plan_paths(
    scope_paths: tuple[str, ...], execution_grant: PlanningExecutionGrant | None
) -> tuple[tuple[str, ...], PlanningExecutionGrant | None]:
    """Canonical spelling for the scope paths and the grant's declared dirty paths (same function for both)."""

    scope = tuple(canonical_plan_path(path) for path in scope_paths)
    if execution_grant is None:
        return scope, None
    declared = tuple(canonical_plan_path(path) for path in execution_grant.declared_dirty_paths)
    if declared == execution_grant.declared_dirty_paths:
        return scope, execution_grant
    return scope, execution_grant.model_copy(update={"declared_dirty_paths": declared})


def require_declared_scope(declared: tuple[str, ...], scope: tuple[str, ...]) -> None:
    """A planning card may grant only the exact paths presented for human review."""
    outside = sorted(set(declared) - set(scope))
    if outside:
        raise ValueError("declared_dirty_paths must be an exact subset of scope_paths；"
                         f"可改范围未逐项点名：{'、'.join(outside)}")


class PlanningRequestCheck(BaseModel):
    """What a ``plan`` request would be filed as, found without writing anything (``pm plan --dry-run``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_paths: tuple[str, ...]
    declared_dirty_paths: tuple[str, ...]
    classification: IntakeClassification | None
    intake_item_id: str = ""


class PlanningScopeCard(BaseModel):
    """Immutable, pre-authorization scope ready for a later human Decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["planning-scope-card.v1"] = "planning-scope-card.v1"
    request_id: str
    subject_project_id: str
    change_id: str
    scope_paths: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    risks: tuple[str, ...]
    non_goals: tuple[str, ...]
    spec_sources: tuple[tuple[str, str, str], ...]
    spec_content_sha256: tuple[tuple[str, str], ...] = ()
    execution_grant: PlanningExecutionGrant
    plan_hash: str
    executable: Literal[False] = False

    @model_serializer(mode="wrap")
    def _omit_legacy_spec_digests(self, handler: SerializerFunctionWrapHandler) -> Any:
        data = handler(self)
        if not self.spec_content_sha256:
            data.pop("spec_content_sha256", None)
        return data

    def recompute_plan_hash(self) -> str:
        payload = self.model_dump(mode="json", exclude={"schema_version", "plan_hash", "executable"})
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).hexdigest()

    @classmethod
    def from_draft(
        cls,
        draft: PlanningDraft,
        *,
        change_id: str,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        spec_sources: tuple[tuple[str, str, str], ...],
        spec_content_sha256: tuple[tuple[str, str], ...] = (),
        execution_grant: PlanningExecutionGrant | None = None,
    ) -> PlanningScopeCard:
        cleaned_paths = tuple(path.strip() for path in scope_paths)
        if not cleaned_paths or any(not path or "*" in path for path in cleaned_paths):
            raise ValueError("scope_paths must be explicit and must not contain wildcards")
        if len(set(cleaned_paths)) != len(cleaned_paths):
            raise ValueError("scope_paths must be unique")
        cleaned_risks = tuple(item.strip() for item in risks)
        cleaned_non_goals = tuple(item.strip() for item in non_goals)
        if not cleaned_risks or not cleaned_non_goals or any(not item for item in cleaned_risks + cleaned_non_goals):
            raise ValueError("risks and non_goals must be explicit")
        grant = execution_grant or PlanningExecutionGrant(
            adapter=ExecutionAdapterKind.MANUAL,
            approved_model="manual",
        )
        require_declared_scope(grant.declared_dirty_paths, cleaned_paths)
        card = cls(
            request_id=draft.request_id,
            subject_project_id=draft.subject_project_id,
            change_id=change_id,
            scope_paths=cleaned_paths,
            acceptance_criteria=draft.acceptance_criteria,
            risks=cleaned_risks,
            non_goals=cleaned_non_goals,
            spec_sources=spec_sources,
            spec_content_sha256=spec_content_sha256,
            execution_grant=grant,
            plan_hash="",
        )
        return card.model_copy(update={"plan_hash": card.recompute_plan_hash()})


class PmConfirmationKind(StrEnum):
    """The only two human confirmation moments plus the safe execution handoff."""

    APPROVAL = "APPROVAL"
    EXECUTION = "EXECUTION"
    ACCEPTANCE = "ACCEPTANCE"


class PmConfirmationCard(BaseModel):
    """A bounded presentation model; it never owns workflow state."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["pm-confirmation-card.v1"] = "pm-confirmation-card.v1"
    kind: PmConfirmationKind
    mission_id: str
    title: str
    mission_state: MissionState
    summary: str
    acceptance_criteria: tuple[str, ...]
    next_actions: tuple[str, ...]


class PmRunOutcome(BaseModel):
    """Immutable result of one approved run followed by automatic quality verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["pm-run-outcome.v1"] = "pm-run-outcome.v1"
    mission_id: str
    run_id: str
    receipt_status: str
    verified: bool
    checkpoint_id: str = ""
    mission_state: MissionState
    message: str

    @field_validator("mission_id", "run_id")
    @classmethod
    def _validate_required_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("required identifier must not be blank")
        return value

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        if not value.strip() or len(value) > 200:
            raise ValueError("message must be non-empty and at most 200 characters")
        return value

    @model_validator(mode="after")
    def _validate_checkpoint_binding(self) -> PmRunOutcome:
        if self.verified and not self.checkpoint_id:
            raise ValueError("a verified outcome must carry its checkpoint_id")
        if not self.verified and self.checkpoint_id:
            raise ValueError("an unverified outcome must not carry a checkpoint_id")
        return self


class SubmittedPlanningScopeCard(BaseModel):
    """A persisted, not yet approved scope card as it is listed for human review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["submitted-planning-scope-card.v1"] = "submitted-planning-scope-card.v1"
    card: PlanningScopeCard
    objective: str
    revision: int
    superseded: bool
    approval_stage: ScopeApprovalStage = ScopeApprovalStage.AWAITING_REVIEW
    existing_mission_id: str = ""
    submitted_by: str
    submitted_at: str

    @field_validator("objective", "submitted_by", "submitted_at")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("required text must not be blank")
        return value

    @field_validator("revision")
    @classmethod
    def _validate_revision(cls, value: int) -> int:
        if value < 1:
            raise ValueError("revision must be at least 1")
        return value


class PlanningDraftOverview(BaseModel):
    """One planning draft with the stage its scope card has reached."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["planning-draft-overview.v1"] = "planning-draft-overview.v1"
    draft: PlanningDraft
    created_at: str
    change_id: str
    card_revision: int
    approved: bool
    approval_stage: ScopeApprovalStage = ScopeApprovalStage.AWAITING_REVIEW

    @field_validator("created_at")
    @classmethod
    def _validate_created_at(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("created_at must not be blank")
        return value

    @field_validator("card_revision")
    @classmethod
    def _validate_card_revision(cls, value: int) -> int:
        if value < 0:
            raise ValueError("card_revision must not be negative")
        return value


class PlanningApprovalResult(BaseModel):
    """The authorization chain created by approving one pending scope card."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["planning-approval-result.v1"] = "planning-approval-result.v1"
    request_id: str
    subject_project_id: str
    change_id: str
    plan_hash: str
    decision_id: str
    mission_id: str
    work_id: str

    @field_validator(
        "request_id",
        "subject_project_id",
        "change_id",
        "plan_hash",
        "decision_id",
        "mission_id",
        "work_id",
    )
    @classmethod
    def _validate_required_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("required identifier must not be blank")
        return value
