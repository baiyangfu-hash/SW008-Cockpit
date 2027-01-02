"""User-facing PM workflow built solely on Continuity Store truth."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from auto_pm.application.core import long_regression
from auto_pm.application.core.acceptance_runner import (
    AcceptanceScan,
    AcceptanceScanFinding,
    mismatch_lines,
    refusal_reason,
    worktree_environment,
    write_report,
)
from auto_pm.application.core.approval_proof_service import ApprovalProofError, ApprovalProofService
from auto_pm.application.core.continuity_execution_service import (
    ContinuityExecutionError,
    ContinuityExecutionService,
)
from auto_pm.application.core.continuity_query_service import (
    ContinuityQueryError,
    ContinuityQueryService,
)
from auto_pm.application.core.evidence_collection_service import (
    EvidenceCollection,
    EvidenceCollectionError,
    EvidenceCollectionService,
)
from auto_pm.application.core.execution_adapter_service import (
    ExecutionDispatchError,
    ExecutionDispatchResult,
    ExecutionDispatchService,
)
from auto_pm.application.core.local_execution_orchestrator import (
    LocalExecutionOrchestrator,
    LocalExecutionOrchestratorError,
)
from auto_pm.application.core.mission_admission import (
    AdmissionVerdict,
    admission_verdict,
    release_problem,
)
from auto_pm.application.core.mission_service import (
    MissionService,
    MissionServiceError,
    planning_source_fingerprint,
)
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_intake_service import (
    PlanningDomainRequiredError,
    PmIntakeError,
    PmIntakeService,
)
from auto_pm.application.core.project_specification import (
    SpecificationReport,
    inspect_project_specifications,
    scope_spec_domains,
)
from auto_pm.application.core.work_registry_service import WorkRegistryError, WorkRegistryService
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.acceptance_command import shell_fragility_problem
from auto_pm.contracts.continuity import (
    DEFAULT_LEASE_SECONDS,
    RunItem,
    RunState,
    WorkItem,
    WorkState,
)
from auto_pm.contracts.continuity_resume import ContinuityResume, validate_query_resume
from auto_pm.contracts.decision_package import DecisionPackageDTO
from auto_pm.contracts.declared_dirty import declared_dirty_mismatch
from auto_pm.contracts.execution_adapter import ForegroundExecutionReceipt, WorktreeMode
from auto_pm.contracts.intake import IntakeClassification, IntakeKind
from auto_pm.contracts.mission import InternalRoutingPolicy, Mission, MissionState
from auto_pm.contracts.plan_checklist import (
    AcceptanceCheck,
    PlanChecklist,
    plan_checklist_problems,
    plan_checklist_refusal,
)
from auto_pm.contracts.planning_workflow import ScopeApprovalStage
from auto_pm.contracts.pm_facade import (
    PlanningApprovalResult,
    PlanningDraft,
    PlanningDraftOverview,
    PlanningExecutionGrant,
    PlanningRequestCheck,
    PlanningScopeCard,
    PmConfirmationCard,
    PmConfirmationKind,
    PmIntent,
    PmRunOutcome,
    SubmittedPlanningScopeCard,
    canonical_plan_paths,
    require_declared_scope,
)
from auto_pm.contracts.protected_files import (
    enforcement_for_run,
    protected_files_message,
    unauthorised_protected_changes,
)
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.constants import (
    ChangeRequest,
    SpecViolationError,
    validate_business_nature,
    validate_domain,
    validate_impact_scope,
    validate_urgency,
)
from auto_pm.domain.change.decision_service import (
    DecisionError,
    DecisionService,
    DecisionValidationError,
)
from auto_pm.domain.spec.core.vault import (
    SpecVaultError,
    read_agent_spec_documents,
    read_vault_registry,
    resolve_spec_vault,
    spec_document_hashes,
    validate_vault_document,
)
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    authority_paths_covered,
    clean_git_environment,
    require_governed_worktree,
)
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    is_plain_personal_workspace,
    personal_state_root,
    require_original_workstation,
)
from auto_pm.infrastructure.studio_guard import studio_action

log = logging.getLogger(__name__)

_VERIFIED_MESSAGE = "已执行并通过质量验证，等待您的最终验收。"
_NOT_VERIFIED_MESSAGE = "质量验证未通过，已保留现场；未进入验收。"
_NOT_FINISHED_MESSAGE = "执行未完成，未进行质量验证；已保留现场。"
_PLANNING_CHANGE_APPROVAL_STEPS = {
    "draft": ("submitted", "under_review", "approved"),
    "submitted": ("under_review", "approved"),
    "under_review": ("approved",),
}
_PLANNING_CHANGE_APPROVED_STATES = frozenset(
    {"approved", "implementing", "pending_acceptance", "accepting", "completed"}
)
_UNCLASSIFIED_PLAN_REFUSAL = (
    "新需求必须分类：请给出类型（iteration|bug|change|urgent|debt）或已确认的收件箱条目，"
    "不再按旧默认（SCPT、DEF、MODULE、normal）建变更单"
)


class PmFacadeError(RuntimeError):
    """Raised when a user-facing PM action is not legally available."""


def _same_path_set(left: Sequence[str], right: Sequence[str]) -> bool:
    """批准文件清单是集合语义：与书写顺序无关，但重复项也不能掩盖差异（TD-SW008-051）。"""

    return sorted(left) == sorted(right)


def _studio_workspace_root(service: PmFacadeService) -> Path:
    return service._workspace_root


class PmFacadeService:
    """Stateless orchestrating facade for a single approved Mission."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        execution_root: str | Path | None = None,
        store: ContinuityStore | None = None,
        change_service: ChangeService | None = None,
        decision_service: DecisionService | None = None,
        execution_service: ExecutionDispatchService | None = None,
        local_orchestrator: LocalExecutionOrchestrator | None = None,
        planning_lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        if type(planning_lease_seconds) is not int or not 60 <= planning_lease_seconds <= 3600:
            raise PmFacadeError("planning_lease_seconds 必须在 60 到 3600 之间")
        self._planning_lease_seconds = planning_lease_seconds
        self._workspace_root = Path(workspace_root).resolve()
        self._execution_root = Path(execution_root or workspace_root).resolve()
        self._store = store or ContinuityStore(self._workspace_root)
        self._missions = MissionService(self._workspace_root, store=self._store)
        self._works = WorkRegistryService(self._workspace_root, store=self._store)
        self._changes = change_service or planning_changes(self._workspace_root)
        self._decisions = decision_service or DecisionService(self._workspace_root, planning=True)
        self._execution = execution_service or ExecutionDispatchService(
            self._workspace_root,
            execution_root=self._execution_root,
            store=self._store,
        )
        self._local_orchestrator = local_orchestrator or LocalExecutionOrchestrator(
            self._workspace_root,
            execution_root=self._execution_root,
            store=self._store,
        )

    def create_planning_draft(self, intent: PmIntent) -> PlanningDraft:
        """Persist a pre-authorization draft without creating executable state."""

        try:
            return self._store.create_planning_draft(PlanningDraft.from_intent(intent))
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error

    def _planning_classification(
        self,
        request_id: str,
        project_id: str,
        classification: IntakeClassification | None,
        intake_item_id: str,
    ) -> tuple[IntakeClassification | None, str]:
        """Resolve a filing without consuming anything; unclassified legacy requests stay legal."""

        intake = IntakeStore(self._store.workspace_root, self._store.db_path)
        try:
            filing, item_id = intake.resolve_planning_classification(
                request_id, project_id, classification, intake_item_id
            )
            if filing is not None:
                validate_domain(filing.domain)
                validate_business_nature(filing.business_nature)
                validate_impact_scope(list(filing.impact_scope))
                validate_urgency(filing.urgency)
            return filing, item_id
        except (ContinuityStoreError, SpecViolationError) as error:
            raise PmFacadeError(str(error)) from error

    def create_classified_planning_draft(self, intent: PmIntent, kind: IntakeKind) -> PlanningDraft:
        """Persist a pre-authorization draft together with the classification the user chose.

        The cockpit and the SDK file nothing under a default: a draft saved here already carries its kind, so
        the plan built from it is filed by that kind. ``kind`` CHANGE is refused because it also needs an action.
        """

        if kind is not IntakeKind.CHANGE and is_plain_personal_workspace(self._workspace_root):
            # Classification is user intent here; creating formal scope records needs
            # the governed workflow. Persist the chosen type with the draft itself.
            try:
                return self._store.create_planning_draft(PlanningDraft.from_intent(intent), pending_kind=kind)
            except ContinuityStoreError as error:
                raise PmFacadeError(str(error)) from error
        try:
            filing = PmIntakeService(self._execution_root, control_root=self._store.workspace_root).classify(
                intent.subject_project_id,
                kind=kind,
                change_action=None,
                domain="",
                impact_scope=(),
            )
        except PlanningDomainRequiredError as error:
            if kind is IntakeKind.CHANGE or personal_state_root(self._workspace_root) is None:
                raise PmFacadeError(str(error)) from error
            # A personal checkout may have no declared technical stack. Keep the user's
            # choice intact; the agent must supply a domain before a scope may be filed.
            try:
                return self._store.create_planning_draft(PlanningDraft.from_intent(intent), pending_kind=kind)
            except ContinuityStoreError as store_error:
                raise PmFacadeError(str(store_error)) from store_error
        except PmIntakeError as error:
            raise PmFacadeError(str(error)) from error
        draft = self.create_planning_draft(intent)
        try:
            IntakeStore(self._store.workspace_root, self._store.db_path).bind_planning_classification(
                draft.request_id, filing
            )
        except (ContinuityStoreError, ValueError) as error:
            raise PmFacadeError(str(error)) from error
        return draft

    def _refuse_unclassified_plan(
        self, project_id: str, request_id: str, filing: IntakeClassification | None
    ) -> None:
        """Refuse a new plan that nothing classified; only a draft whose CHG is already bound may replay."""

        if filing is not None:
            return
        try:
            bound = any(
                entry.draft.request_id == request_id and entry.change_id
                for entry in self._store.list_planning_drafts(project_id)
            )
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error
        if not bound:
            raise PmFacadeError(_UNCLASSIFIED_PLAN_REFUSAL)

    def create_planning_draft_change(
        self,
        intent: PmIntent,
        *,
        classification: IntakeClassification | None = None,
        intake_item_id: str = "",
    ) -> str:
        """Create or replay the one pre-authorization CHG for a PlanningDraft.

        A request is filed under its own classified domain, nature, scope and urgency. One nothing classified is
        refused; only the replay of a legacy draft whose CHG is already bound keeps its legacy filing.
        """

        filing, intake_item_id = self._planning_classification(
            intent.request_id, intent.subject_project_id, classification, intake_item_id
        )
        self._refuse_unclassified_plan(intent.subject_project_id, intent.request_id, filing)
        draft = self.create_planning_draft(intent)
        domain = "SCPT" if filing is None else filing.domain
        classified_refs = (
            ""
            if filing is None
            else f"; intake_kind={filing.kind.value}"
            + (f"; change_action={filing.change_action.value}" if filing.change_action else "")
            + (f"; intake_item={intake_item_id}" if intake_item_id else "")
        )
        try:
            candidate_change_id = self._changes.next_change_number(draft.subject_project_id, domain)
            change_id = self._store.reserve_planning_draft_change(
                draft.request_id, candidate_change_id
            )
            change = self._changes.create_change_request(
                project_id=draft.subject_project_id,
                domain=domain,
                business_nature="DEF" if filing is None else filing.business_nature,
                impact_scope=["MODULE"] if filing is None else list(filing.impact_scope),
                applicant="PM Facade",
                background=draft.objective,
                necessity="PlanningDraft 需生成可审查的真实 CHG 草稿。",
                references=f"PlanningDraft request_id={draft.request_id}; "
                f"input_fingerprint={draft.input_fingerprint}{classified_refs}",
                urgency="normal" if filing is None else filing.urgency,
                change_number=change_id,
            )
        except (ContinuityStoreError, ValueError) as error:
            raise PmFacadeError(str(error)) from error
        self._validate_planning_change(draft, change_id, change, filing, intake_item_id)
        return change_id

    @staticmethod
    def _validate_planning_change(
        draft: PlanningDraft,
        change_id: str,
        change: ChangeRequest,
        filing: IntakeClassification | None,
        intake_item_id: str,
    ) -> None:
        """Prove a reused CHG still has the exact request identity and legal filing."""
        domain = "SCPT" if filing is None else filing.domain
        replayable_states = {
            "draft",
            "submitted",
            "under_review",
            "approved",
            "conditionally_approved",
            "implementing",
            "pending_acceptance",
            "accepting",
            "completed",
        }
        if change.change_number != change_id or change.status not in replayable_states:
            raise PmFacadeError("PlanningDraft 绑定的 CHG 已被拒绝、关闭或归档，不能恢复范围卡")
        expected_refs = {
            "PlanningDraft request_id": draft.request_id,
            "input_fingerprint": draft.input_fingerprint,
        }
        if filing is not None:
            expected_refs["intake_kind"] = filing.kind.value
            if filing.change_action is not None:
                expected_refs["change_action"] = filing.change_action.value
            if intake_item_id:
                expected_refs["intake_item"] = intake_item_id
        actual_refs: dict[str, str] = {}
        for entry in change.references.split(";"):
            key, separator, value = entry.strip().partition("=")
            if separator:
                if key in actual_refs:
                    raise PmFacadeError("PlanningDraft 的 CHG 引用包含重复身份字段")
                actual_refs[key] = value
        legacy_refs = {
            "PlanningDraft request_id": draft.request_id,
            "input_fingerprint": draft.input_fingerprint,
        }
        # Legacy SDK cards have no intake fields. Permit adding an explicit filing only when
        # both immutable request identity and all existing CHG filing fields already agree.
        legacy_filing = (
            filing is not None
            and not intake_item_id
            and actual_refs == legacy_refs
            and domain == "SCPT"
            and filing.business_nature == "DEF"
            and filing.impact_scope == ("MODULE",)
            and filing.urgency == "normal"
        )
        if (
            change.project_id != draft.subject_project_id
            or change.domain != domain
            or change.business_nature != ("DEF" if filing is None else filing.business_nature)
            or change.impact_scope != (["MODULE"] if filing is None else list(filing.impact_scope))
            or change.urgency != ("normal" if filing is None else filing.urgency)
            or (actual_refs != expected_refs and not legacy_filing)
        ):
            raise PmFacadeError("PlanningDraft 复用的 CHG 分类或请求身份不一致")

    def bind_planning_draft_specs(self, intent: PmIntent) -> tuple[tuple[str, str, str], ...]:
        """Bind a PlanningDraft to the effective Python and PLC spec sources."""

        draft = self.create_planning_draft(intent)
        try:
            existing = self._store.get_planning_draft_specs(draft.request_id, require_binding=False)
            if existing:
                return existing
            return self._store.bind_planning_draft_specs(
                draft.request_id, self._effective_spec_sources(self._spec_domains(intent.subject_project_id))
            )
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error

    def preview_planning_scope_card(
        self,
        intent: PmIntent,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        execution_grant: PlanningExecutionGrant | None = None,
        classification: IntakeClassification | None = None,
        intake_item_id: str = "",
    ) -> PlanningScopeCard:
        """Rebuild an existing plan for approval validation without any durable write."""
        scope_paths, execution_grant = canonical_plan_paths(scope_paths, execution_grant)
        filing, item_id = self._planning_classification(
            intent.request_id, intent.subject_project_id, classification, intake_item_id
        )
        self._require_plan_checklist(
            execution_grant,
            scope_paths=scope_paths,
            risks=risks,
            acceptance_criteria=intent.acceptance_criteria,
            intake_item_id=item_id,
        )
        try:
            draft = self._store.get_planning_draft(intent.request_id)
            if draft != PlanningDraft.from_intent(intent):
                raise PmFacadeError("request_id 已绑定不同输入，拒绝覆盖既有 PlanningDraft")
            overview = next(
                (entry for entry in self._store.list_planning_drafts(intent.subject_project_id)
                 if entry.draft.request_id == intent.request_id),
                None,
            )
            if overview is None or not overview.change_id:
                raise PmFacadeError("PlanningDraft 尚未绑定可供批准的 CHG")
            change = self._changes.get_change_request(
                overview.change_id, project_id=intent.subject_project_id
            )
            if change is None:
                raise PmFacadeError("PlanningDraft 未绑定可读取的真实 CHG")
            self._validate_planning_change(draft, overview.change_id, change, filing, item_id)
            specs = self._store.get_planning_draft_specs(intent.request_id)
            return PlanningScopeCard.from_draft(
                draft,
                change_id=overview.change_id,
                scope_paths=scope_paths,
                risks=risks,
                non_goals=non_goals,
                spec_sources=specs,
                spec_content_sha256=self._desk_spec_hashes(execution_grant, specs),
                execution_grant=execution_grant,
            )
        except (ContinuityStoreError, ValueError) as error:
            raise PmFacadeError(str(error)) from error

    @studio_action(_studio_workspace_root, PmFacadeError)
    def create_planning_scope_card(
        self,
        intent: PmIntent,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        execution_grant: PlanningExecutionGrant | None = None,
        classification: IntakeClassification | None = None,
        intake_item_id: str = "",
    ) -> PlanningScopeCard:
        """Create a reviewable card; classified planning succeeds only after durable submission."""
        card, filing, item_id = self._prepare_planning_scope_card(
            intent,
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            execution_grant=execution_grant,
            classification=classification,
            intake_item_id=intake_item_id,
        )
        if filing is not None:
            self._submit_classified_card(
                card, filing, item_id, "PM Facade", allow_approved_replay=True
            )
        return card

    def _submit_classified_card(
        self,
        card: PlanningScopeCard,
        filing: IntakeClassification,
        item_id: str,
        submitted_by: str,
        *,
        allow_approved_replay: bool,
    ) -> None:
        try:
            IntakeStore(
                self._store.workspace_root, self._store.db_path
            ).submit_classified_planning_scope_card(
                card, filing, item_id, submitted_by,
                allow_approved_replay=allow_approved_replay,
            )
        except (ContinuityStoreError, ValueError) as error:
            raise PmFacadeError(str(error)) from error

    def check_planning_request(
        self,
        intent: PmIntent,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        execution_grant: PlanningExecutionGrant | None,
        classification: IntakeClassification | None,
        intake_item_id: str = "",
        preview_specs: bool = False,
    ) -> PlanningRequestCheck:
        """Everything ``plan`` checks before it writes, and nothing else (D-05 ``pm plan --dry-run``).

        Reads the ledger and the inbox, writes nothing: no draft, no CHG number, no change file.  A request ``plan`` would refuse
        raises here with the same message.
        """

        scope_paths, execution_grant, filing, item_id = self._validate_planning_request(
            intent,
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            execution_grant=execution_grant,
            classification=classification,
            intake_item_id=intake_item_id,
        )
        if preview_specs:
            # A replay must inspect its original binding, never select a newer
            # document in its place. A new request has no ledger to initialize.
            try:
                sources: tuple[tuple[str, str, str], ...] = ()
                if self._store.ledger_exists():
                    for entry in self._store.list_planning_drafts(intent.subject_project_id):
                        if entry.draft.request_id == intent.request_id:
                            if entry.draft != PlanningDraft.from_intent(intent):
                                raise PmFacadeError("request_id 已绑定不同输入，拒绝覆盖既有 PlanningDraft")
                            sources = self._store.get_planning_draft_specs(intent.request_id, require_binding=False)
                            break
                self._check_scope_documents(execution_grant, sources or self.project_spec_sources(intent.subject_project_id))
            except ContinuityStoreError as error:
                raise PmFacadeError(str(error)) from error
        return PlanningRequestCheck(
            scope_paths=scope_paths,
            declared_dirty_paths=execution_grant.declared_dirty_paths if execution_grant is not None else (),
            classification=filing,
            intake_item_id=item_id,
        )

    def _validate_planning_request(
        self,
        intent: PmIntent,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        execution_grant: PlanningExecutionGrant | None,
        classification: IntakeClassification | None,
        intake_item_id: str,
    ) -> tuple[tuple[str, ...], PlanningExecutionGrant | None, IntakeClassification | None, str]:
        """The pure and read-only part of preparing a card: contract validation, classification, the seven-field checklist."""

        scope_paths, execution_grant = canonical_plan_paths(scope_paths, execution_grant)
        try:
            draft = PlanningDraft.from_intent(intent)
            if execution_grant is not None:
                execution_grant = PlanningExecutionGrant.model_validate(
                    execution_grant.model_dump(mode="json")
                )
            PlanningScopeCard.from_draft(
                draft,
                change_id="",
                spec_sources=(),
                scope_paths=scope_paths,
                risks=risks,
                non_goals=non_goals,
                execution_grant=execution_grant,
            )
        except (ValueError, AttributeError) as error:
            raise PmFacadeError(str(error)) from error
        filing, intake_item_id = self._planning_classification(
            intent.request_id, intent.subject_project_id, classification, intake_item_id
        )
        self._refuse_unclassified_plan(intent.subject_project_id, intent.request_id, filing)
        self._require_plan_checklist(
            execution_grant,
            scope_paths=scope_paths,
            risks=risks,
            acceptance_criteria=intent.acceptance_criteria,
            intake_item_id=intake_item_id,
        )
        return scope_paths, execution_grant, filing, intake_item_id

    def _prepare_planning_scope_card(
        self,
        intent: PmIntent,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        execution_grant: PlanningExecutionGrant | None,
        classification: IntakeClassification | None,
        intake_item_id: str,
    ) -> tuple[PlanningScopeCard, IntakeClassification | None, str]:
        """Run the real contract's pure validation before reserving files or durable identities."""
        scope_paths, execution_grant, filing, intake_item_id = self._validate_planning_request(
            intent,
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            execution_grant=execution_grant,
            classification=classification,
            intake_item_id=intake_item_id,
        )

        draft = self.create_planning_draft(intent)
        spec_sources = self.bind_planning_draft_specs(intent)
        content_hashes = self._check_scope_documents(execution_grant, spec_sources)
        change_id = self.create_planning_draft_change(
            intent, classification=filing, intake_item_id=intake_item_id
        )
        try:
            card = PlanningScopeCard.from_draft(
                draft,
                change_id=change_id,
                scope_paths=scope_paths,
                risks=risks,
                non_goals=non_goals,
                spec_sources=spec_sources,
                spec_content_sha256=content_hashes,
                execution_grant=execution_grant,
            )
            return card, filing, intake_item_id
        except ValueError as error:
            raise PmFacadeError(str(error)) from error

    def resolve_approval(
        self, *, approval_pin: str, approver: str, approval_evidence_ref: str, purpose: str, subject: str
    ) -> tuple[str, str]:
        """(approver, evidence) to record: the caller's under the old format check, or the user's PIN proof (gap 9)."""

        try:
            return ApprovalProofService(self._workspace_root).resolve(
                pin=approval_pin,
                approver=approver,
                evidence_ref=approval_evidence_ref,
                purpose=purpose,
                subject=subject,
            )
        except ApprovalProofError as error:
            raise PmFacadeError(str(error)) from error

    def _require_plan_checklist(
        self,
        execution_grant: PlanningExecutionGrant | None,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        acceptance_criteria: tuple[str, ...],
        intake_item_id: str = "",
    ) -> None:
        """Refuse, before any durable write, a plan missing any of the seven mandatory fields."""

        original_words: str | None = None
        if intake_item_id:
            try:
                original_words = IntakeStore(
                    self._store.workspace_root, self._store.db_path
                ).get_item(intake_item_id).ticket.original_words
            except (ContinuityStoreError, ValueError) as error:
                raise PmFacadeError(str(error)) from error
        problems = plan_checklist_problems(
            execution_grant.plan_checklist if execution_grant is not None else None,
            declared=execution_grant.declared_dirty_paths if execution_grant is not None else (),
            scope=scope_paths,
            risks=risks,
            acceptance_criteria=acceptance_criteria,
            original_words=original_words,
        )
        if problems:
            raise PmFacadeError(plan_checklist_refusal(problems))

    @staticmethod
    def _safety_conditions(card: PlanningScopeCard) -> tuple[str, ...]:
        checklist = card.execution_grant.plan_checklist
        if checklist is None:
            return ()
        if checklist.safety_circuit == "是":
            return (
                "safety-circuit: 是（安全区：先仿真，再由用户在 PR 上写“安全签字 + 提交号”后才能合并）",
            )
        return ("safety-circuit: 否",)

    @staticmethod
    def _require_materializable(card: PlanningScopeCard) -> None:
        """Refuse before any write what the Mission authority would refuse after the CHG and Decision are written.

        Approval writes the CHG, then the Decision, and only then builds the Mission authority, whose routing policy
        demands canonical declared paths (D-103). A card the authority would reject must stop here, not leave a Decision
        without a Mission behind.
        """

        # Direct SDK and persisted cards need the same exact scope check as cards
        # constructed by the planning factory, before the first approval write.
        try:
            require_declared_scope(card.execution_grant.declared_dirty_paths, card.scope_paths)
        except ValueError as error:
            raise PmFacadeError(str(error)) from error
        try:
            InternalRoutingPolicy(declared_dirty_paths=card.execution_grant.declared_dirty_paths)
        except ValueError as error:
            raise PmFacadeError(
                "范围卡的 declared_dirty_paths 不是规范写法，批准会留下只有 Decision 的残留；"
                f"请重新 plan（plan 会自动规范化路径）：{error}"
            ) from error

    def _check_scope_documents(
        self, grant: PlanningExecutionGrant | None, sources: tuple[tuple[str, str, str], ...],
    ) -> tuple[tuple[str, str], ...]:
        hashes = self._desk_spec_hashes(grant, sources)
        if not hashes:
            try:
                if resolve_spec_vault(self._workspace_root).bound:
                    read_agent_spec_documents(self._workspace_root, sources)
            except SpecVaultError as error:
                raise PmFacadeError("已绑定的范围规范来源或版本未核验，请先修复规范库或核对原草稿。") from error
        return hashes

    def _desk_spec_hashes(
        self, grant: PlanningExecutionGrant | None, sources: tuple[tuple[str, str, str], ...],
    ) -> tuple[tuple[str, str], ...]:
        if not grant or not grant.allowed_providers:
            return ()
        try:
            return spec_document_hashes(read_agent_spec_documents(self._workspace_root, sources))
        except SpecVaultError as error:
            raise PmFacadeError(str(error)) from error

    def _require_current_spec_content(self, card: PlanningScopeCard) -> None:
        if self._desk_spec_hashes(card.execution_grant, card.spec_sources) != card.spec_content_sha256:
            raise PmFacadeError("规范原文与范围卡绑定的 SHA256 不一致，请复核规范并重新送审。")

    def _require_card_checklist(self, card: PlanningScopeCard) -> None:
        self._require_current_spec_content(card)
        if card.execution_grant.allowed_providers:
            from auto_pm.application.core.agent_registry import registered_roster
            from auto_pm.application.core.agent_worktree_service import BUILTIN_ROSTER

            roster = {**BUILTIN_ROSTER, **registered_roster(self._workspace_root)}
            if set(card.execution_grant.allowed_providers) - roster.keys():
                raise PmFacadeError("范围卡包含未登记的主办")
            for work_id in card.execution_grant.prerequisite_work_ids:
                if self._work(work_id).subject_project_id != card.subject_project_id:
                    raise PmFacadeError("前置 Work 不属于同一工程")
        self._require_materializable(card)
        self._require_plan_checklist(
            card.execution_grant,
            scope_paths=card.scope_paths,
            risks=card.risks,
            acceptance_criteria=card.acceptance_criteria,
        )

    def _require_desk_approval(self, card: PlanningScopeCard, pin: str) -> None:
        if card.execution_grant.allowed_providers:
            from auto_pm.application.core.desk_access import owner_proof

            try:
                owner_proof(self._workspace_root, pin=pin, purpose="desk-authority", subject=card.plan_hash)
            except RuntimeError as error:
                raise PmFacadeError(str(error)) from error

    @studio_action(_studio_workspace_root, PmFacadeError)
    def approve_planning_scope_card(
        self,
        card: PlanningScopeCard,
        *,
        expected_plan_hash: str,
        approver: str,
        approval_evidence_ref: str,
        approval_pin: str = "",
        admission_release_ref: str = "",
    ) -> DecisionPackageDTO:
        """Bind one exact human approval to one real, immutable Decision.

        With a committed approver PIN the approval needs ``approval_pin``; the approver and evidence then come from it.
        """

        actual_hash = self._planning_scope_card_hash(card)
        if not hmac.compare_digest(actual_hash, card.plan_hash) or not hmac.compare_digest(
            actual_hash, expected_plan_hash
        ):
            raise PmFacadeError("PlanningScopeCard plan_hash 已过期或内容发生漂移")
        self._require_card_checklist(card)
        self._require_desk_approval(card, approval_pin)
        approver, approval_evidence_ref = self.resolve_approval(
            approval_pin=approval_pin,
            approver=approver,
            approval_evidence_ref=approval_evidence_ref,
            purpose="approve-scope",
            subject=actual_hash,
        )
        release = self.prove_admission_release(card, admission_release_ref, approval_pin=approval_pin)
        self.admission_check_for_card(card, release)
        return self._approve_proven_planning_scope_card(
            card, actual_hash=actual_hash, approver=approver, approval_evidence_ref=approval_evidence_ref
        )

    def _approve_proven_planning_scope_card(
        self, card: PlanningScopeCard, *, actual_hash: str, approver: str, approval_evidence_ref: str
    ) -> DecisionPackageDTO:
        """The approval after its human evidence has been resolved; only the public entrances call it."""

        try:
            self._decisions.validate_planning_approval(
                approver,
                actual_hash,
                approval_evidence_ref,
            )
            revision, steps = self._planning_change_for_approval(card, approver)
            decision_id = self._store.reserve_planning_draft_decision(
                card.request_id,
                card.change_id,
                actual_hash,
                approver,
                approval_evidence_ref,
                expected_revision=revision,
            )
            # Reservation excludes a conflicting re-plan. If interrupted, the same exact proof may resume.
            for state in steps:
                change = self._changes.transition_status(
                    card.change_id, state, approver=approver,
                    comment=f"user approved planning scope {card.plan_hash}", project_id=card.subject_project_id,
                )
                if change is None or change.status != state:
                    raise PmFacadeError("已预留批准，变更单流转未完成，请用原范围和原批准凭据重试")

            try:
                decision = self._decisions.create_decision(
                    card.change_id,
                    approver,
                    project_id=card.subject_project_id,
                    approved_files=list(card.scope_paths),
                    conditions=[
                        *(f"acceptance: {item}" for item in card.acceptance_criteria),
                        *(f"risk: {item}" for item in card.risks),
                        *(f"non-goal: {item}" for item in card.non_goals),
                        *self._safety_conditions(card),
                    ],
                    decision_id=decision_id,
                    planning_plan_hash=actual_hash,
                    approval_evidence_ref=approval_evidence_ref,
                    planning_request_id=card.request_id,
                    planning_execution_grant=card.execution_grant.model_dump(mode="json"),
                )
            except DecisionValidationError as create_error:
                try:
                    decision = self._decisions.get_decision(decision_id)
                except DecisionError:
                    raise create_error
            self._validate_planning_decision(
                decision,
                card=card,
                approver=approver,
                approval_evidence_ref=approval_evidence_ref,
            )
            return decision
        except (ContinuityStoreError, DecisionError, ValueError) as error:
            raise PmFacadeError(str(error)) from error

    def materialize_planning_mission(
        self,
        card: PlanningScopeCard,
        *,
        created_by: str = "PM Facade",
        admission_release_ref: str = "",
    ) -> Mission:
        """Materialize one Mission only from the card's persisted approval chain.

        A Mission that does not exist yet is admitted first (TD-071 card 3): past the soft limit or
        over paths an open card changes too, only with the user's word, which is then recorded.
        """

        self._require_current_spec_content(card)
        actual_hash = self._planning_scope_card_hash(card)
        if not hmac.compare_digest(actual_hash, card.plan_hash):
            raise PmFacadeError("PlanningScopeCard plan_hash 已过期或内容发生漂移")
        try:
            decision_id = self._store.get_planning_draft_decision_id(
                card.request_id, card.change_id, actual_hash
            )
            decision = self._decisions.get_decision(decision_id)
            approval = decision.metadata.get("planning_approval")
            if not isinstance(approval, dict):
                raise PmFacadeError("Decision 缺少 PlanningScopeCard 批准证据")
            evidence_ref = approval.get("approval_evidence_ref")
            if not isinstance(evidence_ref, str) or not evidence_ref:
                raise PmFacadeError("Decision 缺少非模型自签的批准证据")
            self._validate_planning_decision(
                decision,
                card=card,
                approver=decision.approver,
                approval_evidence_ref=evidence_ref,
            )
            change = self._changes.get_change_request(
                card.change_id, project_id=card.subject_project_id
            )
            if change is None or change.change_number != card.change_id:
                raise PmFacadeError("PlanningScopeCard 未绑定可读取的真实 CHG")
            if change.status not in {"approved", "implementing", "pending_acceptance", "accepting", "completed"}:
                raise PmFacadeError("PlanningScopeCard 绑定的 CHG 尚未批准")
            draft = self._store.get_planning_draft(card.request_id)
            if (
                draft.subject_project_id != card.subject_project_id
                or draft.acceptance_criteria != card.acceptance_criteria
            ):
                raise PmFacadeError("PlanningDraft 与批准范围卡不一致")
            mission_id = self._store.resolve_planning_draft_mission_id(
                card.request_id,
                decision.decision_id,
                decision.change_id,
                actual_hash,
            )
            limit, verdict = self._missions.admit(
                mission_id=mission_id,
                subject_project_id=card.subject_project_id,
                scope_paths=card.scope_paths,
                admission_release_ref=admission_release_ref,
            )
            mission = self._missions.create_from_planning_approval(
                    mission_id=mission_id,
                    draft=draft,
                    decision=decision,
                    plan_hash=actual_hash,
                    created_by=created_by,
                    max_open_per_project=limit,
                    admitted_open_ids=verdict.open_ids,
                )
            self._missions.record_admission(mission.mission_id, verdict, admission_release_ref)
            return mission
        except (ContinuityStoreError, DecisionError, MissionServiceError) as error:
            raise PmFacadeError(str(error)) from error

    def create_planning_work(self, card: PlanningScopeCard, *, owner: str = "PM Facade") -> WorkItem:
        """Derive Work only from the already-materialized Mission for this exact card."""
        self._require_current_spec_content(card)
        actual_hash = self._planning_scope_card_hash(card)
        if not hmac.compare_digest(actual_hash, card.plan_hash):
            raise PmFacadeError("PlanningScopeCard plan_hash 已过期或内容发生漂移")
        try:
            decision_id = self._store.get_planning_draft_decision_id(
                card.request_id, card.change_id, actual_hash
            )
            mission_id = self._store.resolve_planning_draft_mission_id(
                card.request_id, decision_id, card.change_id, actual_hash
            )
            self._missions.get(mission_id)
            return self._works.create_from_mission(
                    mission_id=mission_id, owner=owner, scope_paths=list(card.scope_paths)
                )
        except (ContinuityStoreError, MissionServiceError, WorkRegistryError) as error:
            raise PmFacadeError(str(error)) from error

    def prepare_planning_execution(
        self,
        card: PlanningScopeCard,
        *,
        expected_plan_hash: str,
        lease_token: str,
    ) -> ExecutionDispatchResult:
        """Recover the exact approval chain and prepare one isolated, unstarted Run."""

        actual_hash = self._planning_scope_card_hash(card)
        if not hmac.compare_digest(actual_hash, card.plan_hash) or not hmac.compare_digest(
            actual_hash, expected_plan_hash
        ):
            raise PmFacadeError("PlanningScopeCard plan_hash 已过期或内容发生漂移")
        if card.execution_grant.allowed_providers:
            raise PmFacadeError("手动工单须待负责人切入焦点，再由授权主办通过 agent desk claim 领取")
        if card.execution_grant.required_worktree_mode.value != "ISOLATED":
            raise PmFacadeError("批准式执行必须使用 ISOLATED worktree")
        mission = self.materialize_planning_mission(card)
        work = self.create_planning_work(card)
        if mission.state is MissionState.DRAFT:
            self.plan(mission.mission_id)
            mission = self._mission(mission.mission_id)
        if mission.state is MissionState.AWAITING_APPROVAL:
            self.approve(mission.mission_id, work.work_id)
            mission = self._mission(mission.mission_id)
        if mission.state is not MissionState.ACTIVE or mission.root_work_id != work.work_id:
            raise PmFacadeError("批准请求未恢复为唯一 ACTIVE Mission/root Work")
        suffix = hashlib.sha256(
            f"{card.request_id}\n{actual_hash}".encode()
        ).hexdigest().upper()
        try:
            return self._execution.prepare(
                mission=mission,
                work_id=work.work_id,
                run_id=f"RUN-PLAN-{suffix[:16]}",
                adapter=card.execution_grant.adapter,
                executor_id=card.execution_grant.approved_model,
                lease_token=lease_token,
                lease_seconds=self._planning_lease_seconds,
                idempotency_key=f"planning-execute:{card.request_id}:{actual_hash}",
                operation_id=f"planning-execute:{card.request_id}:{actual_hash}",
                force_isolation=True,
                reconcile_incomplete=True,
            )
        except ExecutionDispatchError as error:
            raise PmFacadeError(str(error)) from error

    def execute_planning_foreground(
        self,
        card: PlanningScopeCard,
        *,
        expected_plan_hash: str,
        lease_token: str,
        lease_token_environment: str,
    ) -> ForegroundExecutionReceipt:
        """Run the approved local Saga in this foreground process until final disposition."""

        dispatch = self.prepare_planning_execution(
            card,
            expected_plan_hash=expected_plan_hash,
            lease_token=lease_token,
        )
        try:
            microtask = self._execution.prepare_microtask(dispatch.intent.operation_id)
            return self._local_orchestrator.execute(
                    dispatch=dispatch,
                    microtask=microtask,
                    lease_token_environment=lease_token_environment,
                )
        except (ExecutionDispatchError, LocalExecutionOrchestratorError) as error:
            raise PmFacadeError(str(error)) from error

    def list_planning_drafts(self, subject_project_id: str) -> tuple[PlanningDraftOverview, ...]:
        """List every planning draft of a project with the stage its scope card has reached."""

        try:
            return self._store.list_planning_drafts(subject_project_id)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error

    def review_change_scope(
        self, change: ChangeRequest, *, control_root: Path,
    ) -> SubmittedPlanningScopeCard | None:
        """Read only the card bound to this CHG. Never substitute the project's focused Mission."""
        if self._workspace_root != control_root or self._store.workspace_root != control_root:
            raise PmFacadeError("范围卡及原工程来源不符")
        pid, number = change.project_id, change.change_number
        drafts = [d for d in self.list_planning_drafts(pid) if d.change_id == number]
        if not drafts:
            return None
        if len(drafts) != 1:
            raise PmFacadeError("变更关联的原请求有歧义")
        entry = drafts[0]
        request = entry.draft.request_id
        filing, item = self._planning_classification(request, pid, None, "")
        self._validate_planning_change(entry.draft, number, change, filing, item)
        if not entry.card_revision:
            return None
        pending = [s for s in self.list_pending_planning_scope_cards(pid)
                   if s.card.change_id == number or s.card.request_id == request]
        if not pending and entry.approval_stage == ScopeApprovalStage.HANDED_OFF:
            missions = [m for m in self._store.list_missions(pid, include_terminal=True)
                        if m.authority.change_id == number]
            if len(missions) != 1:
                raise PmFacadeError("无法唯一定位原工单")
            mission = missions[0]
            binding = self._store.planning_request_for_mission(mission)
            if not binding or binding[0] != request:
                raise PmFacadeError("原工单与请求绑定不符")
            saved = self._store.get_submitted_planning_scope_card(*binding)
            if self.recover_planning_scope_card(mission.mission_id) != saved.card:
                raise PmFacadeError("原工单与范围卡不符")
        elif len(pending) == 1:
            saved = pending[0]
        else:
            raise PmFacadeError("无法唯一定位原范围卡")
        card = saved.card
        if (saved.superseded or saved.revision != entry.card_revision
                or saved.approval_stage != entry.approval_stage
                or (card.subject_project_id, card.change_id, card.request_id) != (pid, number, request)
                or card.recompute_plan_hash() != card.plan_hash):
            raise PmFacadeError("范围卡版本或身份不符")
        return saved

    def list_pending_planning_scope_cards(
        self, subject_project_id: str
    ) -> tuple[SubmittedPlanningScopeCard, ...]:
        """List the newest not yet approved scope card of each request of a project."""

        try:
            return self._store.list_pending_planning_scope_cards(subject_project_id)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error

    @studio_action(_studio_workspace_root, PmFacadeError)
    def submit_planning_scope_card(
        self,
        request_id: str,
        *,
        scope_paths: tuple[str, ...],
        risks: tuple[str, ...],
        non_goals: tuple[str, ...],
        execution_grant: PlanningExecutionGrant,
        submitted_by: str,
        classification: IntakeClassification | None = None,
        intake_item_id: str = "",
    ) -> SubmittedPlanningScopeCard:
        """Build the scope card of a persisted draft and persist it for human approval."""

        grant: object = execution_grant
        if not isinstance(grant, PlanningExecutionGrant):
            raise PmFacadeError("范围卡必须显式给出 execution_grant")
        try:
            draft = self._store.get_planning_draft(request_id)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error
        card, filing, item_id = self._prepare_planning_scope_card(
            PmIntent(
                subject_project_id=draft.subject_project_id,
                request_id=draft.request_id,
                objective=draft.objective,
                acceptance_criteria=draft.acceptance_criteria,
            ),
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            execution_grant=execution_grant,
            classification=classification,
            intake_item_id=intake_item_id,
        )
        try:
            if filing is None:
                self._store.submit_planning_scope_card(card, submitted_by)
            else:
                self._submit_classified_card(
                    card, filing, item_id, submitted_by, allow_approved_replay=False
                )
            return self._store.get_submitted_planning_scope_card(card.request_id, card.plan_hash)
        except (ContinuityStoreError, ValueError) as error:
            raise PmFacadeError(str(error)) from error

    def check_pending_planning_scope_card(self, request_id: str, *, expected_plan_hash: str) -> None:
        """Read-only pre-check of a saved card (exists, current revision, seven fields), so a refusal comes before the PIN."""

        try:
            submitted = self._store.get_submitted_planning_scope_card(request_id, expected_plan_hash)
        except (ContinuityStoreError, ValueError) as error:
            raise PmFacadeError(str(error)) from error
        if submitted.superseded:
            raise PmFacadeError("该范围卡已被新修订取代，请批准最新修订")
        self._require_card_checklist(submitted.card)

    @studio_action(_studio_workspace_root, PmFacadeError)
    def approve_pending_planning_scope_card(
        self,
        request_id: str,
        *,
        expected_plan_hash: str,
        approver: str,
        approval_evidence_ref: str,
        admission_release_ref: str = "",
        approval_pin: str = "",
    ) -> PlanningApprovalResult:
        """Approve one persisted card by plan hash: CHG, Decision, Mission and Work in one call.

        A new card is admitted next to the project's open cards (TD-071 card 3): past the soft limit,
        or over paths an open card also changes, it is stopped with the reason until the user's own
        word is given as ``admission_release_ref``; the release and the overlaps are recorded.
        """

        # A refused approval must write nothing, so the human evidence is checked first.
        approver, approval_evidence_ref = self.resolve_approval(
            approval_pin=approval_pin,
            approver=approver,
            approval_evidence_ref=approval_evidence_ref,
            purpose="approve-scope",
            subject=expected_plan_hash,
        )
        try:
            self._decisions.validate_planning_approval(
                approver, expected_plan_hash, approval_evidence_ref
            )
            submitted = self._store.get_submitted_planning_scope_card(request_id, expected_plan_hash)
            if submitted.superseded:
                raise PmFacadeError("该范围卡已被新修订取代，请批准最新修订")
            card = submitted.card
            self._require_card_checklist(card)
            self._require_desk_approval(card, approval_pin)
            # A release is the user's word too: with a committed PIN it is proven for this card and this release.
            admission_release_ref = self.prove_admission_release(
                card, admission_release_ref, approval_pin=approval_pin
            )
            # Refuse before anything is written; materialize checks again and records the release.
            self.admission_check_for_card(card, admission_release_ref)
            actual_hash = self._planning_scope_card_hash(card)
            if not hmac.compare_digest(actual_hash, card.plan_hash) or not hmac.compare_digest(
                actual_hash, expected_plan_hash
            ):
                raise PmFacadeError("PlanningScopeCard plan_hash 已过期或内容发生漂移")
            decision = self._approve_proven_planning_scope_card(
                card, actual_hash=actual_hash, approver=approver, approval_evidence_ref=approval_evidence_ref
            )
            mission = self.materialize_planning_mission(
                card, admission_release_ref=admission_release_ref
            )
            work = self.create_planning_work(card)
            if card.execution_grant.allowed_providers and mission.state is MissionState.DRAFT:
                self.plan(mission.mission_id)
        except (
            ContinuityStoreError,
            DecisionError,
            MissionServiceError,
            WorkRegistryError,
            ValueError,
        ) as error:
            raise PmFacadeError(str(error)) from error
        return PlanningApprovalResult(
            request_id=card.request_id,
            subject_project_id=card.subject_project_id,
            change_id=card.change_id,
            plan_hash=card.plan_hash,
            decision_id=decision.decision_id,
            mission_id=mission.mission_id,
            work_id=work.work_id,
        )

    def admission_check(
        self, subject_project_id: str, scope_paths: tuple[str, ...], admission_release_ref: str
    ) -> AdmissionVerdict:
        """Soft limit and collision check for a new card; refused without the user's word when either trips."""

        try:
            verdict = admission_verdict(self._store.list_missions(subject_project_id), scope_paths)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error
        if problem := release_problem(verdict, admission_release_ref):
            raise PmFacadeError(problem)
        return verdict

    def admission_check_for_card(self, card: PlanningScopeCard, admission_release_ref: str) -> None:
        """The early admission check of an approval; a retry of an already approved request is not a new card."""

        if not self._planning_request_is_approved(card):
            self.admission_check(card.subject_project_id, card.scope_paths, admission_release_ref)

    def prove_admission_release(
        self, card: PlanningScopeCard, admission_release_ref: str, *, approval_pin: str = ""
    ) -> str:
        """The release to record: unchanged without a committed approver PIN; with one, only the user's PIN releases.

        The PIN is proven for this card's plan hash and this release text together (audit 123 item 4), so a release an
        agent writes on its own, or one typed for another card, is refused before anything is written.
        """

        if not admission_release_ref.strip():
            return admission_release_ref
        try:
            proof = ApprovalProofService(self._workspace_root).require(
                pin=approval_pin,
                purpose="admission-release",
                subject=f"{card.plan_hash}\n{admission_release_ref.strip()}",
            )
        except ApprovalProofError as error:
            raise PmFacadeError(str(error)) from error
        return proof.evidence_ref if proof is not None else admission_release_ref

    def _planning_request_is_approved(self, card: PlanningScopeCard) -> bool:
        return any(
            item.approved
            for item in self._store.list_planning_drafts(card.subject_project_id)
            if item.draft.request_id == card.request_id
        )

    def _planning_change_for_approval(self, card: PlanningScopeCard, approver: str) -> tuple[int, tuple[str, ...]]:
        """Read and check the exact revision, CHG identity and remaining review steps before reservation."""

        overview = next(
            (entry for entry in self._store.list_planning_drafts(card.subject_project_id)
             if entry.draft.request_id == card.request_id),
            None,
        )
        if overview is None or overview.change_id != card.change_id:
            raise PmFacadeError("范围卡与本项目的变更绑定不一致")
        if overview.card_revision:
            submitted = self._store.get_submitted_planning_scope_card(card.request_id, card.plan_hash)
            if submitted.superseded or submitted.card != card:
                raise PmFacadeError("范围卡与已保存的最新修订不一致")
        elif (overview.draft.acceptance_criteria != card.acceptance_criteria
              or self._store.get_planning_draft_specs(card.request_id) != card.spec_sources):
            # Legacy requests predate scope revisions but still bind the CHG, criteria and specs.
            raise PmFacadeError("范围卡与原有草稿或规范绑定不一致")
        change = self._changes.get_change_request(card.change_id, project_id=card.subject_project_id)
        if change is None or change.change_number != card.change_id:
            raise PmFacadeError("PlanningScopeCard 未绑定可读取的真实 CHG")
        filing, item_id = self._planning_classification(card.request_id, card.subject_project_id, None, "")
        self._validate_planning_change(overview.draft, card.change_id, change, filing, item_id)
        steps = _PLANNING_CHANGE_APPROVAL_STEPS.get(change.status, ())
        if steps:
            self._changes.check_planning_approval_steps(
                change, steps, approver=approver, comment=f"user approved planning scope {card.plan_hash}"
            )
        elif change.status not in _PLANNING_CHANGE_APPROVED_STATES:
            raise PmFacadeError(f"PlanningScopeCard 绑定的 CHG 不可批准: {change.status}")
        return overview.card_revision, steps

    def recover_planning_scope_card(self, mission_id: str) -> PlanningScopeCard:
        """Rebuild the exact approved card from persisted, independently bound facts."""

        try:
            mission = self._missions.get(mission_id)
            decision = self._decisions.get_decision(mission.authority.decision_id)
            approval = decision.metadata.get("planning_approval")
            if not isinstance(approval, dict):
                raise PmFacadeError("Mission Decision 缺少 planning_approval")
            request_id = approval.get("request_id")
            plan_hash = approval.get("plan_hash")
            raw_grant = approval.get("execution_grant")
            if not isinstance(request_id, str) or not isinstance(plan_hash, str):
                raise PmFacadeError("Mission Decision 的规划身份不完整")
            grant = PlanningExecutionGrant.model_validate(raw_grant)
            draft = self._store.get_planning_draft(request_id)
            specs = self._store.get_planning_draft_specs(request_id)
            risks = tuple(
                item.removeprefix("risk: ")
                for item in decision.conditions
                if item.startswith("risk: ")
            )
            non_goals = tuple(
                item.removeprefix("non-goal: ")
                for item in decision.conditions
                if item.startswith("non-goal: ")
            )
            card = PlanningScopeCard.from_draft(
                draft,
                change_id=decision.change_id,
                scope_paths=tuple(decision.approved_files),
                risks=risks,
                non_goals=non_goals,
                spec_sources=specs,
                spec_content_sha256=self._desk_spec_hashes(grant, specs),
                execution_grant=grant,
            )
            if (
                mission.subject_project_id != card.subject_project_id
                or mission.authority.change_id != card.change_id
                or not hmac.compare_digest(card.plan_hash, plan_hash)
            ):
                if grant.allowed_providers and card.plan_hash != plan_hash:
                    raise PmFacadeError("规范原文或工单内容与已批准的范围卡 SHA256 不一致，请复核。")
                raise PmFacadeError("Mission、Decision 与 PlanningScopeCard 身份不一致")
            return card
        except (ContinuityStoreError, DecisionError, MissionServiceError, ValueError) as error:
            raise PmFacadeError(str(error)) from error

    def start_approved_mission_foreground(
        self, mission_id: str
    ) -> ForegroundExecutionReceipt:
        """Consume one user confirmation and start the approved isolated execution."""

        self.approve(mission_id)
        card = self.recover_planning_scope_card(mission_id)
        return self.execute_planning_foreground(
            card,
            expected_plan_hash=card.plan_hash,
            lease_token=secrets.token_urlsafe(32),
            lease_token_environment="AUTO_PM_EXECUTION_LEASE_TOKEN",
        )

    def run_approved_planning(
        self,
        card: PlanningScopeCard,
        *,
        expected_plan_hash: str,
        lease_token: str,
        lease_token_environment: str,
    ) -> PmRunOutcome:
        """Run one approved card in isolation, then verify it up to the acceptance gate."""

        if card.execution_grant.allowed_providers:
            raise PmFacadeError("已指定主办的工单只能从 agent desk 领取")
        actual_hash = self._planning_scope_card_hash(card)
        if not hmac.compare_digest(actual_hash, card.plan_hash) or not hmac.compare_digest(
            actual_hash, expected_plan_hash
        ):
            raise PmFacadeError("PlanningScopeCard plan_hash 已过期或内容发生漂移")
        mission = self.materialize_planning_mission(card)
        work = self.create_planning_work(card)
        mission = self._mission(mission.mission_id)
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            return self.verify_for_acceptance(mission.mission_id, lease_token=lease_token)
        if mission.state in {
            MissionState.ACCEPTED,
            MissionState.CLOSED,
            MissionState.CANCELLED,
            MissionState.BLOCKED,
            MissionState.PARKED,
        }:
            raise PmFacadeError("该需求已验收、已结束或被阻塞（或搁着），不能重复执行")
        if mission.state is MissionState.DRAFT:
            self.plan(mission.mission_id)
        self.approve(mission.mission_id, work.work_id)
        self.execute(mission.mission_id)
        receipt = self.execute_planning_foreground(
            card,
            expected_plan_hash=expected_plan_hash,
            lease_token=lease_token,
            lease_token_environment=lease_token_environment,
        )
        if receipt.status != "VERIFYING":
            return PmRunOutcome(
                mission_id=mission.mission_id,
                run_id=receipt.run_id,
                receipt_status=receipt.status,
                verified=False,
                mission_state=self._mission(mission.mission_id).state,
                message=_NOT_FINISHED_MESSAGE,
            )
        outcome = self.verify_for_acceptance(mission.mission_id, lease_token=lease_token)
        return outcome.model_copy(update={"receipt_status": receipt.status})

    def verify_for_acceptance(self, mission_id: str, *, lease_token: str) -> PmRunOutcome:
        """Generate the system-bound quality Checkpoint and open the acceptance gate."""

        return self.verify_for_acceptance_with_reason(mission_id, lease_token=lease_token)[0]

    def verify_for_acceptance_with_reason(
        self, mission_id: str, *, lease_token: str
    ) -> tuple[PmRunOutcome, str]:
        """The very verification ``verify_for_acceptance`` runs, plus why the quality gate
        refused (empty when verified); ``pm verify`` prints it for the IDE agent."""

        mission = self._mission(mission_id)
        if mission.state not in {MissionState.ACTIVE, MissionState.ACCEPTANCE_PENDING}:
            raise PmFacadeError("当前 Mission 不在可验证状态")
        if mission.authority.routing.allowed_providers:
            self.recover_planning_scope_card(mission_id)
        if not mission.root_work_id:
            raise PmFacadeError("Mission 缺少根 Work，不能验证")
        work = self._work(mission.root_work_id)
        try:
            runs = self._store.list_runs(work.work_id, include_terminal=True)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error
        if not runs or runs[0].state is not RunState.VERIFYING:
            raise PmFacadeError("最新 Run 未处于 VERIFYING，不能验证")
        run = runs[0]
        try:
            owner_id = self._store.get_lease(run.run_id).owner_id
            lease_epoch = self._store.get_grant_epoch(run.run_id)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error
        checkpoint_id = f"CP-{run.run_id}-VERIFY"
        # A fresh lease after a park must produce evidence newer than the park checkpoint.
        # Renewals keep their epoch, so retrying the same verification remains idempotent.
        if lease_epoch > 1:
            checkpoint_id += f"-E{lease_epoch}"
        try:
            collector = EvidenceCollectionService(self._workspace_root)
            # Same comparison as the acceptance gate, before anything is written.
            mismatch = declared_dirty_mismatch(
                ContinuityExecutionService.checkpoint_dirty_paths(collector.collect(run)),
                run.declared_dirty_paths,
            )
            if mismatch:
                return self._not_verified(mission, run, mismatch)
            protected_note, protected_block = self._protected_file_note(run)
            if protected_block:
                return self._not_verified(mission, run, protected_note)
            # The verifier runs the approved acceptance commands itself; a "done" the agent reports is not evidence.
            acceptance_note, acceptance_block = self._run_approved_acceptance_checks(mission, run)
            if acceptance_block:
                return self._not_verified(mission, run, acceptance_note)
            protected_note = "；".join(note for note in (protected_note, acceptance_note) if note)
            profile = collector.checkpoint_profile_for_run(run)
            ContinuityExecutionService(
                self._workspace_root, store=self._store
            ).append_verified_checkpoint(
                checkpoint_id=checkpoint_id,
                run_id=run.run_id,
                owner_id=owner_id,
                lease_token=lease_token,
                project_root=Path(run.worktree_path),
                profile=profile,
            )
        except (ContinuityExecutionError, EvidenceCollectionError) as error:
            # An expected refusal is a sentence for the user, not a stack trace on the terminal (D1/D3/D4):
            # the traceback stays available at DEBUG.
            log.warning(
                "质量验证未通过: mission=%s run=%s: %s",
                mission.mission_id, run.run_id, error,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            # The cockpit keeps its fixed sentence here (as before); only ``pm verify`` prints the reason.
            outcome, _ = self._not_verified(mission, run)
            return outcome, str(error)
        try:
            # Open the gate only when the very check ``accept`` applies would pass.
            self._require_current_acceptance_checkpoint(mission)
        except PmFacadeError as error:
            return self._not_verified(mission, run, str(error))
        if mission.state is MissionState.ACTIVE:
            mission = self._transition(
                mission,
                MissionState.ACCEPTANCE_PENDING,
                root_work_id=mission.root_work_id,
                action="verify",
            )
        return PmRunOutcome(
            mission_id=mission.mission_id,
            run_id=run.run_id,
            receipt_status=run.state.value,
            verified=True,
            checkpoint_id=checkpoint_id,
            mission_state=mission.state,
            message=_VERIFIED_MESSAGE,
        ), protected_note

    def _original_approval(self, mission: Mission) -> tuple[DecisionPackageDTO, str | None]:
        decision_id = mission.authority.decision_id
        try:
            plan_hash = self._store.approved_plan_hash_for_decision(decision_id)
            decisions = self._decisions if plan_hash else DecisionService(self._workspace_root)
            decision = decisions.get_decision(decision_id)
        except (OSError, DecisionError, ContinuityStoreError) as error:
            raise PmFacadeError(f"批准凭据无法核验，请恢复原审批记录：{error}") from error
        if decision.project_id != mission.subject_project_id or decision.change_id != mission.authority.change_id:
            raise PmFacadeError("批准凭据与当前任务的工程或变更单不符")
        if decision.decision_conclusion not in {"approved", "conditionally_approved"}:
            raise PmFacadeError("批准凭据没有有效的批准结论")
        if plan_hash is not None:
            if planning_source_fingerprint(decision, plan_hash) != mission.authority.audit.source_fingerprint:
                raise PmFacadeError("批准凭据与创建任务时的原始记录不符，请恢复后重验")
        return decision, plan_hash

    def _handoff_approval(self, mission: Mission) -> tuple[PlanningScopeCard | None, str]:
        decision, plan_hash = self._original_approval(mission)
        authority = mission.authority
        if not authority_paths_covered(authority.scope_paths, decision.approved_files):
            raise PmFacadeError("工单范围超出原批准")
        metadata = decision.metadata.get("planning_approval")
        legacy = metadata is None or (isinstance(metadata, dict) and metadata.get("schema_version") == "planning-approval.v1"
                                      and "execution_grant" not in metadata)
        if legacy and not authority.routing.allowed_providers:
            # Older Decisions can authorize a scope without a submitted checklist or a dispatch receipt.
            return None, ""
        if not isinstance(metadata, dict) or not plan_hash or metadata.get("plan_hash") != plan_hash:
            raise PmFacadeError("原审批与范围绑定不符")
        request = metadata.get("request_id")
        if not isinstance(request, str) or self._store.resolve_planning_draft_mission_id(
            request, decision.decision_id, decision.change_id, plan_hash,
        ) != mission.mission_id:
            raise PmFacadeError("原审批属于另一张工单")
        if not authority.routing.allowed_providers:
            return None, f"planning-execute:{request}:{plan_hash}"
        card = self._store.get_submitted_planning_scope_card(request, plan_hash).card
        self._validate_planning_decision(decision, card=card, approver=decision.approver,
                                         approval_evidence_ref=metadata.get("approval_evidence_ref", ""))
        grant = card.execution_grant
        if (authority.scope_paths != card.scope_paths or authority.routing.allowed_providers != grant.allowed_providers
                or authority.routing.required_worktree_mode != grant.required_worktree_mode
                or authority.routing.declared_dirty_paths != grant.declared_dirty_paths
                or authority.routing.prerequisite_work_ids != grant.prerequisite_work_ids):
            raise PmFacadeError("工单与原范围卡不符")
        return card, "desk:" + mission.mission_id

    def _check_handoff_station(self, mission: Mission, run: RunItem, operation: str) -> None:
        work = self._store.get_work(run.work_id)
        if (work.work_id != mission.root_work_id or work.subject_project_id != mission.subject_project_id
                or work.authorization_ref != mission.authority.decision_id
                or not authority_paths_covered(run.owned_paths, work.scope_paths)
                or not authority_paths_covered(work.scope_paths, mission.authority.scope_paths)):
            raise PmFacadeError("原工位不属于这张工单")
        intent = self._store.get_execution_intent(operation) if operation else None
        receipt = intent.receipt if intent else None
        path = Path(run.worktree_path)
        if operation and receipt is None:
            raise PmFacadeError("缺少原工位回执")
        if receipt and (
            receipt.mission_id != mission.mission_id or receipt.subject_project_id != mission.subject_project_id
            or receipt.work_id != work.work_id or receipt.run_id != run.run_id
            or receipt.owner_id != run.executor_id or receipt.git_head != run.git_head
            or Path(receipt.worktree_path) != path
        ):
            raise PmFacadeError("工位回执与原 Run 不符")
        isolated = mission.authority.routing.required_worktree_mode is WorktreeMode.ISOLATED
        if not run.git_head:
            raise PmFacadeError("原 Run 缺少 Git 基线")
        if isolated and (path == self._workspace_root or (receipt and receipt.worktree_mode is not WorktreeMode.ISOLATED)):
            raise PmFacadeError("原隔离工位缺失")
        require_governed_worktree(
            self._workspace_root, path, expected_head=run.git_head, allow_external_linked=True,
            expected_branch=receipt.branch_name if receipt and receipt.branch_name else None,
        )
        if path != self._workspace_root:
            require_original_workstation(path, run.created_at)

    def handoff_evidence(self, mission: Mission, run: RunItem | None) -> tuple[PlanningScopeCard | None, str]:
        """Inspect the original authorization and station independently; never materialize either."""
        issues: list[str] = []
        card = None
        operation = "desk:" + mission.mission_id if mission.authority.routing.allowed_providers else ""
        try:
            card, operation = self._handoff_approval(mission)
        except (PmFacadeError, ContinuityStoreError, DecisionError, OSError, ValueError):
            issues.append("原审批或范围绑定无法核验")
        if run is not None:
            try:
                self._check_handoff_station(mission, run, operation)
            except (PmFacadeError, PersonalWorkspaceError, ControlRootGuardError, ContinuityStoreError, OSError, ValueError):
                issues.append("原工位不存在或与原 Run 的 Git 身份不符")
        return card, "；".join(issues)

    def _approved_acceptance_checks(self, mission: Mission) -> tuple[AcceptanceCheck, ...] | None:
        """The acceptance commands the user approved with the plan; None for a mission approved without any."""

        decision, plan_hash = self._original_approval(mission)
        approval = decision.metadata.get("planning_approval")
        if approval is None and plan_hash is None:
            return None  # a readable, non-planning legacy Decision
        if not isinstance(approval, dict):
            raise PmFacadeError("批准凭据缺少原始范围记录")
        if approval.get("schema_version") == "planning-approval.v1" and "execution_grant" not in approval:
            return None
        grant = approval.get("execution_grant")
        if plan_hash is None or approval.get("plan_hash") != plan_hash:
            raise PmFacadeError("批准凭据缺少原账本的范围绑定")
        if approval.get("schema_version") != "planning-approval.v2" or not isinstance(grant, dict):
            raise PmFacadeError("批准凭据的执行授权无效，请恢复原记录")
        raw = grant.get("plan_checklist")
        if raw is None:
            return None
        try:
            return PlanChecklist.model_validate(raw).acceptance_checks
        except ValueError as error:
            raise PmFacadeError(f"批准的验收命令读不出来：{error}") from error

    def scan_approved_acceptance_commands(self, project_id: str) -> AcceptanceScan:
        """Read-only: which approved acceptance commands of the project's open Missions ``pm verify`` would refuse.

        Run on the machine that holds the ledger before a release: an old approval whose command cannot run (or needs a
        shell) is refused at ``pm verify`` and must be re-planned and approved again by the user.  Nothing is executed or
        written.
        """

        findings: list[AcceptanceScanFinding] = []
        fragile: list[AcceptanceScanFinding] = []
        missions = commands = 0
        for mission in self._store.list_missions(project_id):
            try:
                checks = self._approved_acceptance_checks(mission)
            except PmFacadeError as error:
                findings.append(AcceptanceScanFinding(mission.mission_id, 0, "", str(error)))
                continue
            if checks is None:
                continue
            missions += 1
            for index, check in enumerate(checks, start=1):
                commands += 1
                reason = refusal_reason(check.command, cwd=self._store.workspace_root)
                if reason:
                    findings.append(AcceptanceScanFinding(mission.mission_id, index, check.command, reason))
                    continue
                fragility = shell_fragility_problem(check.command)
                if fragility:
                    fragile.append(AcceptanceScanFinding(mission.mission_id, index, check.command, fragility))
        return AcceptanceScan(missions, commands, tuple(findings), tuple(fragile))

    def _run_approved_acceptance_checks(self, mission: Mission, run: Any) -> tuple[str, bool]:
        """Execute every approved command from the control root: (note for ``pm verify``, whether it must refuse).

        Approved commands are written the way ``cockpit-entry`` teaches -- from the workspace root (``.venv\\Scripts\\python.exe
        -B main.py plc check …``, ``git -C .auto-pm\\worktrees\\trae …``) -- and cockpit commands refuse to run inside a
        worktree (WS-001), so the working directory is the control root.  What the commands must judge is the Run's worktree:
        ``AUTO_PM_WORKSPACE`` / ``AUTO_PM_CONTROL_ROOT`` point the cockpit's own commands at it (data = worktree, ledger =
        control root), ``AUTO_PM_RUN_WORKTREE`` and the ``{worktree}`` placeholder serve pytest and scripts.
        """

        try:
            checks = self._approved_acceptance_checks(mission)
        except PmFacadeError as error:
            return str(error), True
        if checks is None:
            return "批准时没有登记验收命令（旧批准），验收命令未执行", False
        if not checks:
            return "", False
        # A long pytest regression is not run here (900 s per command, and the machine's memory): its ``long-run`` record is the evidence.
        runs = long_regression.run_checks(
            checks,
            cwd=self._store.workspace_root,
            extra_env=worktree_environment(run.worktree_path, self._store.workspace_root),
            worktree=str(run.worktree_path),
            run_id=str(run.run_id),
            run_started=str(getattr(run, "created_at", "") or ""),
        )
        try:
            report = write_report(self._store.workspace_root, run.run_id, runs)
        except OSError as error:
            return f"验收命令的执行记录写不进（{error}），不能算验收命令已执行", True
        problems = mismatch_lines(runs)
        if problems:
            return f"验收命令未通过（记录 {report}）：" + "；".join(problems), True
        return f"验收命令已逐条执行，{len(runs)}/{len(runs)} 条与批准的退出码一致（记录 {report}）", False

    @staticmethod
    def _protected_file_changes(run: Any) -> tuple[str, ...] | None:
        """Protected paths whose content differs from the commit the Run started from; None when Git cannot say."""

        worktree, base = str(run.worktree_path), str(run.git_head)
        if not worktree or not base:
            return None
        names: set[str] = set()
        added: set[str] = set()
        try:
            for args, is_added in (
                (("diff", "--name-only", "--no-renames", "-z", base), False),
                (("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", base), True),
                (("ls-files", "--others", "--exclude-standard", "-z"), True),
            ):
                done = subprocess.run(
                    ["git", "-C", worktree, *args],
                    capture_output=True,
                    check=False,
                    timeout=60,
                    env=clean_git_environment(),
                )
                if done.returncode != 0 or done.stderr.strip():
                    return None
                # Strict on purpose: a path that does not decode would otherwise become a different string and could slip past the
                # protected-path comparison; "Git cannot say" (None) is the fail-closed answer.
                found = {item for item in done.stdout.decode("utf-8").split("\0") if item}
                names.update(found)
                if is_added:
                    added.update(found)
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return None
        return unauthorised_protected_changes(names, getattr(run, "owned_paths", ()) or (), added)

    def _protected_file_note(self, run: Any) -> tuple[str, bool]:
        """(message for ``pm verify``, whether it must refuse); the refusal only applies in "block" mode."""

        changed = self._protected_file_changes(run)
        enforcement = enforcement_for_run(getattr(run, "created_at", ""))
        if changed is None:
            # TD-SW008-225（用户 2026-10-31 “全部按推荐”）：读不出 Git 记录就当没有证据；新 Run 判不过，
            # 10-30 之前批准的老 Run 仍只警告（它们是在没有授权字段的规则下批的）。
            if enforcement == "block":
                return "无法核对受保护文件（读不到 Git 记录），不能证明没有改测试或门禁脚本；请先修好工作树的 Git 再验证。", True
            return "警告：无法核对受保护文件（读不到 Git 记录），请人工确认没有改测试或门禁脚本。", False
        message = protected_files_message(changed, enforcement=enforcement)
        if message:
            log.warning("受保护文件被改动: run=%s %s", run.run_id, changed)
        return message, bool(changed) and enforcement == "block"

    @staticmethod
    def _not_verified(mission: Mission, run: Any, reason: str = "") -> tuple[PmRunOutcome, str]:
        """The refused outcome plus its full reason (``pm verify`` prints it; the message is capped)."""
        message = f"{_NOT_VERIFIED_MESSAGE}原因：{reason}" if reason else _NOT_VERIFIED_MESSAGE
        if reason:
            log.warning("质量验证未通过: mission=%s run=%s %s", mission.mission_id, run.run_id, reason)
        return PmRunOutcome(
            mission_id=mission.mission_id,
            run_id=run.run_id,
            receipt_status=run.state.value,
            verified=False,
            mission_state=mission.state,
            message=message if len(message) <= 200 else message[:199] + "…",
        ), reason

    @staticmethod
    def _planning_scope_card_hash(card: PlanningScopeCard) -> str:
        return card.recompute_plan_hash()

    @staticmethod
    def _validate_planning_decision(
        decision: DecisionPackageDTO,
        *,
        card: PlanningScopeCard,
        approver: str,
        approval_evidence_ref: str,
    ) -> None:
        metadata = decision.metadata.get("planning_approval")
        expected_metadata = {
            "schema_version": "planning-approval.v2",
            "plan_hash": card.plan_hash,
            "approval_evidence_ref": approval_evidence_ref,
            "request_id": card.request_id,
            "execution_grant": card.execution_grant.model_dump(mode="json"),
        }
        if (
            decision.project_id != card.subject_project_id
            or decision.change_id != card.change_id
            or not _same_path_set(decision.approved_files, card.scope_paths)
            or decision.approver != approver
            or decision.decision_conclusion not in {"approved", "conditionally_approved"}
            or metadata != expected_metadata
        ):
            raise PmFacadeError("既有 Decision 与 PlanningScopeCard 批准事实不一致")

    def project_spec_sources(self, project_id: str) -> tuple[tuple[str, str, str], ...]:
        """Read the same effective specification revisions a scope card would bind, without creating it."""
        return self._effective_spec_sources(self._spec_domains(project_id))

    def project_specification_status(self, project_id: str) -> SpecificationReport:
        return inspect_project_specifications(self._workspace_root, self._spec_domains(project_id))

    def _spec_domains(self, project_id: str) -> frozenset[str]:
        """范围卡要挂哪几个领域的规范（TD-SW008-568）：Python 项目只挂 python，PLC 项目只挂 plc。

        已核实的独立业务类型按登记选域。没有该依据且技术栈不明时仍检查两个领域。
        """
        try:
            subject = WorkspaceContextService(str(self._workspace_root)).resolve(
                project_id=project_id, start_path=self._workspace_root
            ).subject
        except WorkspaceContextError:
            return scope_spec_domains("unknown")
        return scope_spec_domains(subject.stack, business_type=subject.business_type)

    def _effective_spec_sources(
        self, domains: frozenset[str] = frozenset({"python", "plc"})
    ) -> tuple[tuple[str, str, str], ...]:
        sources: list[tuple[str, str, str]] = []
        covered_domains: set[str] = set()
        try:
            vault = resolve_spec_vault(self._workspace_root)
            for spec_id, entry in read_vault_registry(vault)["specs"].items():
                domain = entry.get("domain")
                if not isinstance(domain, str) or domain not in domains or entry.get("lifecycle") not in ("stable", "active"):
                    continue
                if vault.bound:
                    path = str(validate_vault_document(vault, spec_id, entry))
                else:
                    # Older draft hashes include the registry's original workspace-relative spelling.
                    path = entry.get("canonical_path")
                    if not isinstance(path, str) or not path.strip():
                        raise PmFacadeError(f"规范 {spec_id} 缺少 canonical_path")
                    if not isinstance(entry.get("version"), str) or not entry["version"].strip():
                        raise PmFacadeError(f"规范 {spec_id} 缺少 version")
                    resolved = vault.resolve_document(path)
                    if not resolved.is_relative_to(self._workspace_root):
                        raise PmFacadeError(f"规范 {spec_id} 路径越出工作区: {path}")
                    if not resolved.is_file():
                        raise PmFacadeError(f"规范文件不存在: {spec_id} -> {path}")
                sources.append((spec_id, path, entry["version"]))
                covered_domains.add(domain)
        except SpecVaultError as error:
            raise PmFacadeError(str(error)) from error
        missing = set(domains) - covered_domains
        if missing:
            raise PmFacadeError(f"规范注册表缺少有效领域: {', '.join(sorted(missing))}")
        return tuple(sorted(sources))

    def plan(self, mission_id: str) -> PmConfirmationCard:
        """Present the first confirmation card and persist only its legal state change."""
        mission = self._mission(mission_id)
        if mission.state is MissionState.DRAFT:
            mission = self._transition(
                mission,
                MissionState.AWAITING_APPROVAL,
                root_work_id=None,
                action="plan",
            )
        if mission.state is not MissionState.AWAITING_APPROVAL:
            raise PmFacadeError("当前 Mission 不能生成开工确认卡")
        return self._card(
            mission,
            PmConfirmationKind.APPROVAL,
            "请确认需求、验收条件和授权边界；确认后驾驶舱才会安排执行。",
            ("approve", "cancel"),
        )

    def approve(self, mission_id: str, root_work_id: str = "", *, evidence: str = "") -> PmConfirmationCard:
        """Apply the first approval using the Mission-bound Work when available.

        ``evidence`` (the user's words, ``user-confirmation:<where>``) goes into the transition's idempotency key, as ``accept`` does.
        """
        mission = self._mission(mission_id)
        requested_root_work_id = root_work_id.strip()
        bound_root_work_id = mission.root_work_id
        if (
            requested_root_work_id
            and bound_root_work_id
            and requested_root_work_id != bound_root_work_id
        ):
            raise PmFacadeError("该需求已绑定其他内部授权，拒绝切换执行范围")
        effective_root_work_id = bound_root_work_id or requested_root_work_id
        if not effective_root_work_id:
            raise PmFacadeError("该需求尚未完成内部授权，暂时不能开始执行")
        if mission.state is MissionState.AWAITING_APPROVAL:
            work = self._work(effective_root_work_id)
            if work.state not in {WorkState.READY, WorkState.IN_PROGRESS}:
                raise PmFacadeError("需求尚未获得对应授权，不能开始执行")
            mission = self._transition(
                mission,
                MissionState.ACTIVE,
                root_work_id=effective_root_work_id,
                action="approve",
                evidence=evidence,
            )
        if mission.state is not MissionState.ACTIVE:
            raise PmFacadeError("当前 Mission 不能进入执行态")
        return self._card(
            mission,
            PmConfirmationKind.EXECUTION,
            "已获批准；驾驶舱将在授权边界内安排执行、恢复与分流。",
            ("execute", "resume"),
        )

    def confirm_start(self, mission_id: str, *, approval_evidence_ref: str = "") -> PmConfirmationCard:
        """Perform the user's one start confirmation without requesting internal IDs.

        A Mission approved by ``pm approve --request-id`` is still DRAFT with its Work
        created but not bound; the IDE-agent lane (gap 8) starts here, so the same two
        steps ``run_approved_planning`` takes (plan, then bind the card's own Work) are
        taken first.  Nothing is relaxed: the Work exists only for this approved card.  ``approval_evidence_ref`` (the user's
        words an agent session brought, checked by the command) is kept on the approval transition, so who confirmed can be told.
        """
        mission = self._mission(mission_id)
        if mission.state is MissionState.DRAFT:
            self.plan(mission.mission_id)
            mission = self._mission(mission.mission_id)
        root_work_id = ""
        if mission.state is MissionState.AWAITING_APPROVAL and not mission.root_work_id:
            root_work_id = self._planning_work_id(mission)
        self.approve(mission_id, root_work_id, evidence=approval_evidence_ref)
        return self.execute(mission_id)

    def _planning_work_id(self, mission: Mission) -> str:
        """The one Work derived from this Mission's own Decision, or '' when there is none yet."""
        try:
            works = self._store.list_works(mission.subject_project_id, include_terminal=False)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error
        matches = [
            work.work_id
            for work in works
            if work.work_id.startswith("WORK-MSN-")
            and work.authorization_ref == mission.authority.decision_id
            and work.state in {WorkState.READY, WorkState.IN_PROGRESS}
        ]
        if len(matches) > 1:
            raise PmFacadeError("该需求对应多个内部授权，拒绝猜测执行范围")
        return matches[0] if matches else ""

    def execute(self, mission_id: str) -> PmConfirmationCard:
        """Start the Mission's authorized root Work, without creating hidden state."""
        mission = self._mission(mission_id)
        if mission.state is not MissionState.ACTIVE or not mission.root_work_id:
            raise PmFacadeError("当前 Mission 不在可执行状态")
        work = self._work(mission.root_work_id)
        if work.state is WorkState.READY:
            try:
                self._works.transition(
                    work.work_id,
                    WorkState.IN_PROGRESS,
                    f"pm-execute:{mission.mission_id}:work-v{work.version}",
                )
            except WorkRegistryError as error:
                raise PmFacadeError(str(error)) from error
        elif work.state is not WorkState.IN_PROGRESS:
            raise PmFacadeError("root Work 不在可执行状态")
        return self._card(
            mission,
            PmConfirmationKind.EXECUTION,
            "执行已由驾驶舱接管；只有越出授权边界或需要最终验收时才会打扰你。",
            ("resume",),
        )

    def resume(
        self,
        *,
        project_id: str = "",
        invocation_path: str | None = None,
        work_id: str = "",
        run_id: str = "",
    ) -> ContinuityResume:
        """Return a strictly read-only recovery view for a new PM conversation."""
        return self._query(
            project_id=project_id, invocation_path=invocation_path, work_id=work_id, run_id=run_id, requested_action=""
        )

    def orient(
        self,
        *,
        project_id: str = "",
        invocation_path: str | None = None,
        work_id: str = "",
        run_id: str = "",
        requested_action: str = "",
    ) -> ContinuityResume:
        """The same read-only view as ``resume``, plus an explicit answer for one asked action (runtime-capabilities.v2)."""
        return self._query(
            project_id=project_id,
            invocation_path=invocation_path,
            work_id=work_id,
            run_id=run_id,
            requested_action=requested_action,
        )

    def _query(
        self, *, project_id: str, invocation_path: str | None, work_id: str, run_id: str, requested_action: str
    ) -> ContinuityResume:
        try:
            answer = ContinuityQueryService(self._workspace_root, execution_root=self._execution_root).query(
                project_id=project_id,
                invocation_path=invocation_path,
                work_id=work_id,
                run_id=run_id,
                requested_action=requested_action,
            )
            return validate_query_resume(answer, require_query=True)
        except (ContinuityQueryError, ValueError) as error:
            raise PmFacadeError(str(error)) from error

    @studio_action(_studio_workspace_root, PmFacadeError)
    def accept(self, mission_id: str, *, approval_pin: str = "", approval_evidence_ref: str = "") -> PmConfirmationCard:
        """Record only the final user acceptance after verification has reached its gate.

        With a committed approver PIN the acceptance needs ``approval_pin`` (checked after the quality gate, before any write).
        Without one, the user's words an agent session brought (``approval_evidence_ref``, checked by the command) are kept on
        the transition instead of the bare ``format-only:pm-accept``.
        """
        mission = self._mission(mission_id)
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            self._require_current_acceptance_checkpoint(mission)
            try:
                proof = ApprovalProofService(self._workspace_root).require(
                    pin=approval_pin, purpose="accept", subject=mission.mission_id
                )
            except ApprovalProofError as error:
                raise PmFacadeError(str(error)) from error
            mission = self._transition(
                mission,
                MissionState.ACCEPTED,
                root_work_id=mission.root_work_id,
                action="accept",
                # The PIN reference (key id) stays in the transition record, so who accepted can be told afterwards.
                evidence=proof.evidence_ref if proof is not None else (approval_evidence_ref.strip() or "format-only:pm-accept"),
            )
        if mission.state is not MissionState.ACCEPTED:
            raise PmFacadeError("当前 Mission 尚未到达用户验收门")
        return self._card(
            mission,
            PmConfirmationKind.ACCEPTANCE,
            "请确认最终验收；确认后驾驶舱才会执行关闭和台账闭环。",
            ("close",),
        )

    def acceptance_gate_reason(self, mission_id: str) -> str:
        """Explain, read-only, why final acceptance is not yet allowed.

        Returns an empty string only when the very checks that ``accept`` applies
        would pass; otherwise returns the same user-facing reason ``accept`` would
        raise.  It never writes Mission, Work, Run, Checkpoint or lease state.
        """
        mission = self._mission(mission_id)
        if mission.state is not MissionState.ACCEPTANCE_PENDING:
            return "当前 Mission 尚未到达用户验收门"
        try:
            self._require_current_acceptance_checkpoint(mission)
        except PmFacadeError as error:
            return str(error)
        return ""

    def _require_current_acceptance_checkpoint(self, mission: Mission) -> None:
        """Require the newest Run to carry current, passing quality evidence.

        Mission state is only the user-facing phase marker.  It cannot replace
        the immutable Run/Checkpoint evidence chain that proves the approved
        work was actually verified.
        """

        if mission.authority.routing.allowed_providers:
            self.recover_planning_scope_card(mission.mission_id)
        if not mission.root_work_id:
            raise PmFacadeError("Mission 缺少根 Work，不能执行验收")
        self._approved_acceptance_checks(mission)  # refuse a changed or missing approval after verification
        work = self._work(mission.root_work_id)
        runs = self._store.list_runs(work.work_id, include_terminal=True)
        if not runs:
            raise PmFacadeError("根 Work 尚无可验收的 Run")
        run = runs[0]
        if run.state is not RunState.VERIFYING:
            raise PmFacadeError("最新 Run 未处于 VERIFYING，不能使用旧成功或失败证据验收")
        checkpoint = self._store.latest_checkpoint(run.run_id)
        if checkpoint is None:
            raise PmFacadeError("最新 VERIFYING Run 缺少 Checkpoint")
        if checkpoint.git_head != run.git_head:
            raise PmFacadeError("Checkpoint 与最新 Run 基线不一致")
        mismatch = declared_dirty_mismatch(checkpoint.dirty_paths, run.declared_dirty_paths)
        if mismatch:
            raise PmFacadeError(mismatch)
        if len(checkpoint.evidence) != 1:
            raise PmFacadeError("Checkpoint 必须包含唯一的自动质量证据")

        try:
            envelope = json.loads(checkpoint.evidence[0])
            receipt = envelope["quality_receipt"]
            project_root = receipt["project_root"]
            if not isinstance(project_root, str) or not project_root:
                raise ValueError("project_root")
            collector = EvidenceCollectionService(self._workspace_root)
            collection = collector.collect(run)
        except (EvidenceCollectionError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise PmFacadeError("最新 Checkpoint 证据无效或已过期") from error
        if not self._acceptance_evidence_is_current(
            checkpoint.evidence[0], collection, run, project_root
        ):
            raise PmFacadeError("最新 Checkpoint 未证明当前通过的质量证据")

    @staticmethod
    def _acceptance_evidence_is_current(
        serialized: str,
        collection: EvidenceCollection,
        run: Any,
        project_root: str,
    ) -> bool:
        """Validate a generic content-bound quality receipt without C03 coupling."""

        try:
            envelope = json.loads(serialized)
            if isinstance(envelope, dict) and envelope.get("schema_version") in {
                "checkpoint-evidence.v2",
                "checkpoint-evidence.v3",
                "checkpoint-evidence.v4",
            }:
                return EvidenceCollectionService.checkpoint_evidence_is_current(
                    serialized, collection, run, project_root
                )
            expected_keys = {
                "schema_version", "collection", "collection_hash", "quality_receipt",
                "receipt_hash", "envelope_hash",
            }
            if not isinstance(envelope, dict) or set(envelope) != expected_keys:
                return False
            unsigned = {key: value for key, value in envelope.items() if key != "envelope_hash"}
            if (
                serialized != PmFacadeService._canonical_json(envelope)
                or not isinstance(envelope["envelope_hash"], str)
                or not hmac.compare_digest(
                    envelope["envelope_hash"], PmFacadeService._evidence_hash(unsigned)
                )
                or envelope["schema_version"] != "checkpoint-evidence.v1"
                or envelope["collection"] != PmFacadeService._collection_payload(collection)
                or not isinstance(envelope["collection_hash"], str)
                or not hmac.compare_digest(envelope["collection_hash"], collection.content_hash)
            ):
                return False
            receipt = envelope["quality_receipt"]
            if not isinstance(receipt, dict):
                return False
            receipt_keys = {
                "run_id", "baseline_git_head", "candidate_path", "project_root",
                "evidence_hash", "gates", "evidence_current", "evidence_error", "status",
            }
            if set(receipt) != receipt_keys:
                return False
            candidate = Path(collection.worktree_path).resolve()
            resolved_project_root = Path(project_root).resolve()
            resolved_project_root.relative_to(candidate)
            if not (resolved_project_root / "pyproject.toml").is_file():
                return False
            receipt_payload = {key: value for key, value in receipt.items() if key != "status"}
            gates = receipt["gates"]
            gate_keys = {
                "name", "command", "cwd", "exit_code", "output_digest", "output_summary",
            }
            if (
                not isinstance(envelope["receipt_hash"], str)
                or not hmac.compare_digest(
                    envelope["receipt_hash"], PmFacadeService._evidence_hash(receipt_payload)
                )
                or receipt["status"] != "PASS"
                or receipt["run_id"] != run.run_id
                or receipt["baseline_git_head"] != run.git_head
                or receipt["candidate_path"] != collection.worktree_path
                or receipt["project_root"] != str(resolved_project_root)
                or receipt["evidence_hash"] != collection.content_hash
                or receipt["evidence_current"] is not True
                or receipt["evidence_error"] is not None
                or not isinstance(gates, list)
                or tuple(gate.get("name") for gate in gates if isinstance(gate, dict))
                != ("pytest", "ruff", "mypy")
                or not all(
                    isinstance(gate, dict)
                    and set(gate) == gate_keys
                    and isinstance(gate["command"], list)
                    and all(isinstance(item, str) for item in gate["command"])
                    and isinstance(gate["cwd"], str)
                    and gate["exit_code"] == 0
                    and isinstance(gate["output_digest"], str)
                    and bool(gate["output_digest"])
                    and isinstance(gate["output_summary"], str)
                    for gate in gates
                )
            ):
                return False
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return False
        return True

    @staticmethod
    def _collection_payload(collection: EvidenceCollection) -> dict[str, object]:
        """Render the immutable collection payload protected by the envelope."""

        return {
            "run_id": collection.run_id,
            "baseline_git_head": collection.baseline_git_head,
            "worktree_path": collection.worktree_path,
            "staged_paths": list(collection.staged_paths),
            "unstaged_paths": list(collection.unstaged_paths),
            "untracked_paths": list(collection.untracked_paths),
            "untracked_content_hashes": [
                {"path": path, "sha256": digest}
                for path, digest in collection.untracked_content_hashes
            ],
            "staged_diff": collection.staged_diff,
            "staged_diff_sha256": hashlib.sha256(
                collection.staged_diff.encode("utf-8")
            ).hexdigest(),
            "unstaged_diff": collection.unstaged_diff,
            "unstaged_diff_sha256": hashlib.sha256(
                collection.unstaged_diff.encode("utf-8")
            ).hexdigest(),
        }

    @staticmethod
    def _canonical_json(payload: object) -> str:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _evidence_hash(payload: object) -> str:
        return hashlib.sha256(PmFacadeService._canonical_json(payload).encode("utf-8")).hexdigest()

    @staticmethod
    def compatibility_notice() -> str:
        """Keep the historic name discoverable without loading its quarantined implementation."""
        return "兼容提示：pm-workflow 已退役隔离；请使用 pm plan / approve / execute / resume / accept。"

    def _mission(self, mission_id: str) -> Mission:
        try:
            return self._missions.get(mission_id)
        except MissionServiceError as error:
            raise PmFacadeError(str(error)) from error

    def _work(self, work_id: str) -> WorkItem:
        try:
            return self._store.get_work(work_id)
        except ContinuityStoreError as error:
            raise PmFacadeError(str(error)) from error

    def _transition(
        self,
        mission: Mission,
        new_state: MissionState,
        *,
        root_work_id: str | None,
        action: str,
        evidence: str = "",
    ) -> Mission:
        key = f"pm-{action}:{mission.mission_id}:v{mission.version}"
        if evidence.startswith("user-confirmation:"):
            key += f":{evidence}"
        try:
            return self._missions.transition(
                    mission_id=mission.mission_id,
                    expected_version=mission.version,
                    new_state=new_state,
                    root_work_id=root_work_id,
                    idempotency_key=key,
                    acceptance_evidence=evidence,
                )
        except MissionServiceError as error:
            raise PmFacadeError(str(error)) from error

    @staticmethod
    def _card(
        mission: Mission,
        kind: PmConfirmationKind,
        summary: str,
        next_actions: tuple[str, ...],
    ) -> PmConfirmationCard:
        return PmConfirmationCard(
            kind=kind,
            mission_id=mission.mission_id,
            title=mission.title,
            mission_state=mission.state,
            summary=summary,
            acceptance_criteria=mission.acceptance_criteria,
            next_actions=next_actions,
        )
