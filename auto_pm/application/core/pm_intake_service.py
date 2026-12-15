"""PM front desk: record, confirm and file inbox items without touching the current focus."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from auto_pm.application.core.approval_proof_service import ApprovalProofError, ApprovalProofService
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.business_type import get_business_type
from auto_pm.contracts.intake import (
    DEFAULT_IMPACT_SCOPE,
    OPEN_INTAKE_STATUSES,
    ChangeAction,
    DailyRoute,
    IntakeClassification,
    IntakeItem,
    IntakeKind,
    IntakeNote,
    IntakeStatus,
    NoteStatus,
    TriageTicket,
    UrgentCriterion,
    parse_evidence,
)
from auto_pm.contracts.workspace_context import ContextProject
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.constants import (
    SpecViolationError,
    validate_domain,
    validate_impact_scope,
)
from auto_pm.domain.change.decision_service import DecisionError, DecisionService
from auto_pm.domain.change.file_locator import ChangeFileLocator
from auto_pm.domain.change.parser import ChgParser
from auto_pm.domain.change.path_resolver import monitoring_dir_name
from auto_pm.infrastructure.continuity_store import ContinuityStoreError
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    clean_git_environment,
    require_governed_worktree,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded_text
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_planning import personal_project_cabinet
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.infrastructure.studio_journal import StudioStateError

_STACK_DOMAINS = {"plc": "PLC", "python": "SCPT"}


class PmIntakeError(RuntimeError):
    """Raised when an inbox action is not legally available."""


class PlanningDomainRequiredError(PmIntakeError):
    """The project has no declared stack from which to select a filing domain."""


class PmIntakeService:
    """Validate and persist inbox items; recording never changes Mission, Work, Run or lease."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        control_root: str | Path | None = None,
        store: IntakeStore | None = None,
        change_service: ChangeService | None = None,
    ) -> None:
        self._workspace_root = Path(workspace_root).resolve()
        self._control_root = Path(control_root or workspace_root).resolve()
        if store is not None and store.workspace_root != self._control_root:
            raise PmIntakeError("收件箱账本与指定控制根不一致")
        self._store = store or IntakeStore(self._control_root)
        self._changes = change_service

    def _project(self, project_id: str) -> tuple[ContextProject, Path]:
        """Anchor evidence to the registered subject, including when called from a candidate worktree."""
        try:
            subject = WorkspaceContextService(str(self._control_root)).resolve(
                project_id=project_id, start_path=self._control_root
            ).subject
            primary = self._control_root / subject.path
            if self._workspace_root in (self._control_root, primary):
                return subject, primary
            station = require_governed_worktree(
                self._control_root, self._workspace_root, allow_external_linked=True
            )
            project = require_safe_workspace_path(station, station / subject.path, label="登记工程")
            if not project.is_dir():
                raise PmIntakeError(f"工位缺少登记工程: {project_id}")
            if subject.source != "personal-workspace":
                anchor = ProjectScanner(str(station)).try_identify_project(str(project))
                if not anchor or anchor.project_id != project_id:
                    raise PmIntakeError(f"工位工程与登记编号不一致: {project_id}")
            return subject, project
        except (WorkspaceContextError, ControlRootGuardError, OSError) as error:
            raise PmIntakeError(f"无法核实分诊所属工程 {project_id}: {error}") from error

    def registered_relative_path(self, project_id: str) -> Path:
        """Return the subject prefix shared by the control checkout and its verified execution checkout."""
        subject, _ = self._project(project_id)
        return Path(subject.path)

    def require_scope_paths(self, project_id: str, paths: Sequence[str]) -> None:
        """Validate proposed workspace-relative names in the selected checkout and the control checkout."""
        subject, selected = self._project(project_id)
        prefix = Path(subject.path)
        try:
            primary = require_safe_workspace_path(self._control_root, self._control_root / prefix, label="登记工程")
            projects = dict.fromkeys((selected, primary))
            for name in dict.fromkeys(paths):
                parse_evidence(f"file:{name}")
                path = Path(name)
                if not path.is_relative_to(prefix):
                    raise PmIntakeError("申报的范围不在原分诊工程内")
                relative = path.relative_to(prefix)
                for project in projects:
                    require_safe_workspace_path(project, project / relative, label="范围文件")
        except ControlRootGuardError as error:
            raise PmIntakeError(str(error)) from error

    def require_selected_project(self, project_id: str) -> None:
        """A separate execution checkout must belong to this ledger, even for read-only queries."""
        if self._workspace_root != self._control_root:
            self._project(project_id)

    @staticmethod
    def domain_for_stack(stack: str, *, business_type: str = "") -> str | None:
        direct = _STACK_DOMAINS.get(stack.lower())
        if direct is not None:
            return direct
        controlled = get_business_type(business_type)
        return controlled.change_domain if controlled is not None else None

    def resolve_domain(self, project_id: str, explicit: str = "") -> str:
        """Prefer an explicit domain, otherwise use the stack or registered business type."""

        subject, _ = self._project(project_id)
        if explicit:
            try:
                validate_domain(explicit)
            except SpecViolationError as error:
                raise PmIntakeError(str(error)) from error
            return explicit
        stack = subject.stack
        domain = self.domain_for_stack(stack, business_type=subject.business_type)
        if domain is None:
            raise PlanningDomainRequiredError(
                f"无法从项目技术栈推断技术领域（栈: {stack}），请显式给出 --domain"
            )
        return domain

    def classify(
        self,
        project_id: str,
        *,
        kind: IntakeKind,
        change_action: ChangeAction | None,
        domain: str,
        impact_scope: Sequence[str],
    ) -> IntakeClassification:
        """Build a classification whose domain and scope are legal for a change request."""

        scope = tuple(impact_scope) or DEFAULT_IMPACT_SCOPE
        try:
            classification = IntakeClassification(
                kind=kind,
                change_action=change_action,
                domain=self.resolve_domain(project_id, domain),
                impact_scope=scope,
            )
            validate_impact_scope(list(classification.impact_scope))
        except (ValueError, SpecViolationError) as error:
            raise PmIntakeError(str(error)) from error
        return classification

    def propose(
        self,
        *,
        request_id: str,
        project_id: str,
        title: str,
        classification: IntakeClassification,
        ticket: TriageTicket,
        proposed_by: str,
        from_note: str = "",
        triaged_by: str = "",
    ) -> tuple[IntakeItem, bool]:
        """Record one proposed item; the second value is False when this was a replay.

        ``from_note`` turns that raw note into the item in the same store transaction; ``triaged_by`` is who the command
        saw in its environment, never what the caller states.
        """

        _, project = self._project(project_id)
        try:
            validate_domain(classification.domain)
            self._check_evidence(ticket, project_id, project)
        except (ControlRootGuardError, SpecViolationError, OSError) as error:
            raise PmIntakeError(str(error)) from error
        if (
            ticket.urgent_criterion is UrgentCriterion.SAFETY
            and "SAFE" not in classification.impact_scope
        ):
            raise PmIntakeError("安全类紧急事项的影响范围必须包含 SAFE")
        try:
            return self._store.add_item(
                request_id=request_id,
                project_id=project_id,
                title=title,
                classification=classification,
                ticket=ticket,
                proposed_by=proposed_by,
                from_note=from_note,
                triaged_by=triaged_by,
            )
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error

    def note(
        self,
        *,
        request_id: str,
        project_id: str,
        title: str,
        original_words: str,
        kind_hint: IntakeKind,
        recorded_by: str,
    ) -> tuple[IntakeNote, bool]:
        """Record one raw note (one sentence and the original words); False means this was a replay."""

        self._project(project_id)
        try:
            return self._store.add_note(
                request_id=request_id,
                project_id=project_id,
                title=title,
                original_words=original_words,
                kind_hint=kind_hint,
                recorded_by=recorded_by,
            )
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error

    def list_notes(
        self, project_id: str, statuses: tuple[NoteStatus, ...] = (NoteStatus.RAW,)
    ) -> tuple[IntakeNote, ...]:
        """List the notes of one project in the order they were recorded; read-only."""

        self.require_selected_project(project_id)
        try:
            return self._store.list_notes(project_id, statuses)
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error

    def confirm(
        self,
        item_id: str,
        *,
        ticket_hash: str,
        approver: str = "",
        approval_evidence_ref: str = "",
        pin: str = "",
        note: str = "",
    ) -> IntakeItem:
        """Record the human confirmation of the exact ticket content."""

        return self._decide(
            item_id, IntakeStatus.CONFIRMED, ticket_hash, approver, approval_evidence_ref, note, pin
        )

    def reject(
        self,
        item_id: str,
        *,
        ticket_hash: str,
        approver: str = "",
        approval_evidence_ref: str = "",
        pin: str = "",
        note: str = "",
    ) -> IntakeItem:
        """Record the human rejection of the exact ticket content."""

        return self._decide(
            item_id, IntakeStatus.REJECTED, ticket_hash, approver, approval_evidence_ref, note, pin
        )

    def get(self, item_id: str) -> IntakeItem:
        """Read one item."""

        try:
            item = self._store.get_item(item_id)
            self.require_selected_project(item.project_id)
            return item
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error

    def list_items(
        self,
        project_id: str,
        statuses: tuple[IntakeStatus, ...] = OPEN_INTAKE_STATUSES,
    ) -> tuple[IntakeItem, ...]:
        """List the items of one project in the order they were proposed."""

        self.require_selected_project(project_id)
        try:
            return self._store.list_items(project_id, statuses)
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error

    def plan_classification(
        self,
        project_id: str,
        *,
        request_id: str,
        kind: IntakeKind | None,
        change_action: ChangeAction | None,
        domain: str,
        impact_scope: Sequence[str],
        inbox_id: str,
    ) -> tuple[IntakeClassification | None, str]:
        """Decide how a plan request is classified: from its inbox item, its options or its binding.

        Returns ``(None, "")`` only when nothing classifies the request, which the caller must refuse.
        """

        self.require_selected_project(project_id)
        try:
            filed, resolved_item_id = self._store.resolve_planning_classification(
                request_id, project_id, None, inbox_id
            )
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error
        if filed is not None:
            if (
                (kind is not None and kind is not filed.kind)
                or (change_action is not None and change_action is not filed.change_action)
                or (domain and domain != filed.domain)
                or (impact_scope and tuple(impact_scope) != filed.impact_scope)
            ):
                raise PmIntakeError(
                    "命令行分类与收件箱条目的分类不一致"
                    if resolved_item_id
                    else "PlanningDraft 已绑定的分类与命令行分类不一致"
                )
            return filed, resolved_item_id
        try:
            hint = self._store.planning_kind_hint(request_id)
        except ContinuityStoreError as error:
            raise PmIntakeError(str(error)) from error
        if hint is not None:
            if kind is not None and kind is not hint:
                raise PmIntakeError("计划类型与用户保存的草稿类型不同")
            kind = hint
        if kind is None:
            return None, ""
        return (
            self.classify(
                project_id,
                kind=kind,
                change_action=change_action,
                domain=domain,
                impact_scope=impact_scope,
            ),
            "",
        )

    def _decide(
        self,
        item_id: str,
        status: IntakeStatus,
        ticket_hash: str,
        approver: str,
        approval_evidence_ref: str,
        note: str,
        pin: str,
    ) -> IntakeItem:
        item = self.get(item_id)
        try:
            proofs = ApprovalProofService(self._control_root)
            if item.ticket.daily is not None or proofs.enforced():
                require_owner_session()
                if item.ticket_hash != ticket_hash:
                    raise PmIntakeError("ticket_hash 与所选分诊单不一致，请刷新后再决定")
                owner = proofs.committed_studio_owner() if item.ticket.daily else None
                proof = proofs.attest(pin, purpose=f"inbox-{status.value.lower()}", subject=f"{item_id}:{ticket_hash}")
                if owner and (proof.key_id != owner.key_id or proofs.committed_studio_owner() != owner):
                    raise PmIntakeError("本分诊决定须由已登记的工作室负责人作出")
                if approver and approver != proof.approver:
                    raise PmIntakeError("填写的批准人和口令登记不一致")
                approver, approval_evidence_ref = proof.approver, proof.evidence_ref
            if status is IntakeStatus.CONFIRMED and item.ticket.daily and item.ticket.daily.route is not DailyRoute.FORMAL:
                status = IntakeStatus.FILED
            DecisionService.validate_planning_approval(
                approver, ticket_hash, approval_evidence_ref
            )
            return self._store.decide_item(
                item_id,
                status=status,
                ticket_hash=ticket_hash,
                decided_by=approver.strip(),
                decision_ref=approval_evidence_ref,
                note=note,
            )
        except (ApprovalProofError, StudioStateError, DecisionError, ContinuityStoreError) as error:
            raise PmIntakeError(str(error)) from error

    def _check_evidence(self, ticket: TriageTicket, project_id: str, project: Path) -> None:
        for entry in ticket.evidence:
            kind, value = parse_evidence(entry)
            if kind == "file":
                # Accept old workspace-relative citations only when they name this project.
                relative = Path(value)
                if project.is_relative_to(self._workspace_root):
                    prefix = project.relative_to(self._workspace_root)
                    if relative.is_relative_to(prefix):
                        relative = relative.relative_to(prefix)
                target = require_safe_workspace_path(project, project / relative, label="取证文件")
                if not target.is_file():
                    raise PmIntakeError(f"登记工程内没有此普通文件: {value}")
            elif kind == "note":
                try:
                    source = self._store.get_note(value)
                except ContinuityStoreError as error:
                    raise PmIntakeError(str(error)) from error
                if source.project_id != project_id:
                    raise PmIntakeError("原话取证记录不属于登记工程")
            elif kind == "chg":
                self._require_change(value, project_id, project)
            elif kind == "commit":
                self._require_commit(value, project)
            elif kind == "ledger":
                self._require_ledger_row(value, project)
            # cmd: is a statement of what was run, not independent verification.

    def _require_change(self, number: str, project_id: str, project: Path) -> None:
        if self._changes is not None:
            change = self._changes.get_change_request(number, project_id)
        else:
            cabinets = [project]
            private = personal_state_root(self._control_root)
            if private:
                private_cabinet = personal_project_cabinet(private, project_id)
                if private_cabinet.is_dir():
                    cabinets.append(private_cabinet)
            family = "-".join(number.split("-")[:2])
            matches = []
            for cabinet in cabinets:
                for layout in ChangeFileLocator.CHANGE_FILE_SEARCH_PATHS:
                    path = require_safe_workspace_path(
                        cabinet, cabinet / layout / family / f"{number}.md", label="取证变更单"
                    )
                    if path.is_file():
                        matches.append(path)
            if len(matches) > 1:
                raise PmIntakeError(f"工程内变更单 {number} 有多份，请用 file: 指定共享文件")
            change = ChgParser().parse(str(matches[0])) if matches else None
        if change is None or change.project_id != project_id or change.change_number != number:
            raise PmIntakeError(f"登记工程内没有相符的变更单: {number}")

    def _require_commit(self, name: str, project: Path) -> None:
        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return run_git_bounded_text(
                ["git", "-C", str(project), *args], default_timeout=30.0, error_cls=PmIntakeError,
                where=project, env=clean_git_environment(), capture_output=True, check=False,
            )

        location = git("rev-parse", "--show-toplevel")
        if location.returncode or not location.stdout.strip():
            raise PmIntakeError("无法核实登记工程的 Git 仓库")
        repository = Path(location.stdout.strip()).resolve()
        if not any(repository.is_relative_to(root) for root in (self._control_root, self._workspace_root)):
            raise PmIntakeError("取证仓库位于登记工作空间之外")
        if git("cat-file", "-e", f"{name}^{{commit}}").returncode:
            raise PmIntakeError(f"取证提交不存在于登记仓库: {name}")
        if project != repository:
            # One monorepo can contain several projects. A commit affecting only a sibling proves nothing here.
            changed = git("diff-tree", "--root", "-m", "-r", "--no-commit-id", "--name-only", name, "--", ".")
            if changed.returncode or not changed.stdout.strip():
                raise PmIntakeError(f"取证提交没有涉及登记工程: {name}")

    @staticmethod
    def _require_ledger_row(ledger_id: str, project: Path) -> None:
        row = re.compile(rf"^\|\s*{re.escape(ledger_id)}\s*\|", re.MULTILINE)
        directory = require_safe_workspace_path(
            project, project / monitoring_dir_name(str(project)) / "02_整改项", label="取证台账"
        )
        for path in sorted(directory.rglob("*.md")):
            checked = require_safe_workspace_path(project, path, label="取证台账")
            if not checked.is_file():
                continue
            try:
                text = checked.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise PmIntakeError(f"取证台账无法读取: {path.name}") from error
            if row.search(text):
                return
        raise PmIntakeError(f"登记工程内没有此台账行: {ledger_id}")
