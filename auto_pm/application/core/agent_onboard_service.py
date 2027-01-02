"""Strictly single-project, non-mutating read-only onboarding and requirement clarification.

Guarantees:
1. Never calls ``PmCockpitService.snapshot()`` or ``BossTodayService.report()`` across
   all workspace mappings, so an unrelated/corrupted sibling project B is never touched
   when onboarding project A.
2. Non-mutating read-only boundary:
   - Never modifies the engineering workspace, sibling projects, user profile, or Git,
     never creates ``continuity.db``, never writes report artifacts, and never performs
     network calls.
   - When ``continuity.db`` does not yet exist, zero disk I/O occurs anywhere.
   - When ``continuity.db`` already exists, ``ContinuityStore`` takes an ephemeral read
     snapshot inside the OS temp directory (outside the workspace, to avoid Windows WAL
     lock contention) and removes it before returning; the original ledger/WAL remain
     untouched and query results are strictly filtered by ``project_id``.
3. Separates installation runtime location, explicit project+profile binding identity,
   and execution authority.
4. Resolves advisory role guidance by lifecycle stage AND confirmed assignment (not stack alone),
   and provides a real read-only ``agent clarify`` gate before drafting any pending scope card.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from auto_pm.application.core.agent_desk import AgentDeskService
from auto_pm.application.core.approval_proof_service import ApprovalProofService
from auto_pm.application.core.continuity_execution_service import ContinuityExecutionService
from auto_pm.application.core.execution_supervisor_service import ExecutionSupervisorService
from auto_pm.application.core.first_claim import claim_role
from auto_pm.application.core.local_execution_orchestrator import LocalExecutionOrchestrator
from auto_pm.application.core.local_project_registration import (
    active_local_ids,
    local_child_git_identity,
)
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.project_specification import (
    inspect_project_specifications,
    order_specification_evidence,
    project_baseline,
    scope_spec_domains,
    specification_summary,
)
from auto_pm.application.core.role_pack_service import RolePackService
from auto_pm.application.core.studio_state_service import studio_mode
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.continuity import RunItem, RunState
from auto_pm.contracts.execution_adapter import execution_role_for_stack
from auto_pm.contracts.intake import OPEN_INTAKE_STATUSES, NoteStatus
from auto_pm.contracts.mission import Mission, MissionState
from auto_pm.contracts.workspace_context import WorkspaceContext
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.decision_service import DecisionService
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.control_root_guard import ControlRootGuardError, PathAccessDeniedError
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import (
    PersonalRegistrationAccessError,
    PersonalWorkspaceError,
    checkout_identity,
    enclosing_personal_workspace,
    personal_registration_access,
    personal_state_root,
    rebound_git_identity,
)

SCHEMA_VERSION = "agent-onboard.v1"
CLARIFY_SCHEMA_VERSION = "agent-clarify.v1"
HANDOFF_SCHEMA_VERSION = "agent-onboard-handoff.v1"
_PERSONAL_HANDOFF_ID = re.compile(r"personal:[0-9a-f]{24}")
_TEAM_HANDOFF_ID = re.compile(r"team-(workspace|personal):[0-9a-f]{24}")

CheckStatus = Literal["pass", "warn", "blocked", "unchecked", "not_applicable"]

_VAGUE_OBJECTIVE_MARKERS = (
    "优化一下",
    "改一下",
    "看看",
    "处理一下",
    "修一下",
    "完善一下",
    "调整一下",
    "帮我做",
)


def missing_handoff_evidence(row: dict[str, Any]) -> list[str]:
    """Keep the top-level action and both read-only reports on the same evidence requirements."""
    return [
        label
        for key, label in (
            ("request_id", "请求"),
            ("mission_id", "工单"),
            ("run_id", "Run"),
            ("workstation_path", "工位"),
            ("checkpoint_id", "断点"),
        )
        if not isinstance(row[key], str) or not row[key].strip()
    ]


class AgentOnboardError(RuntimeError):
    """Raised when a single project cannot be safely bound or verified for read-only onboarding."""

    def __init__(self, message: str, *, reason_code: str = "") -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _personal_registration_unavailable() -> AgentOnboardError:
    return AgentOnboardError(
        "当前会话看不到交接所需的原个人登记。请由原桌面用户在工程中心核对接管状态；"
        "若登记正常，请按客户端权限流程，授权在原用户桌面会话执行同一条只读命令。",
        reason_code="PERSONAL_REGISTRATION_UNAVAILABLE",
    )


def _handoff_source_unavailable() -> AgentOnboardError:
    return AgentOnboardError(
        "当前会话无法确认旧交接入口的登记来源。请在工程中心核对原工程并重新复制入口。",
        reason_code="HANDOFF_SOURCE_UNAVAILABLE",
    )


def _binding_identity_mismatch() -> AgentOnboardError:
    return AgentOnboardError(
        "项目绑定身份与交接时不一致，已停止读取。请到工程中心核对原工程，并重新复制 Agent 入门入口。",
        reason_code="BINDING_IDENTITY_MISMATCH",
    )


def _team_ledger_unavailable() -> AgentOnboardError:
    return AgentOnboardError(
        "当前会话无法读取交接所需的原账本。请在原驾驶舱窗口核对账本后重试。",
        reason_code="TEAM_LEDGER_UNAVAILABLE",
    )


def _personal_project_not_registered() -> AgentOnboardError:
    return AgentOnboardError(
        "当前用户数据范围内未找到此目录的个人登记。请在工程中心核对原工程及登记状态。",
        reason_code="PERSONAL_PROJECT_NOT_REGISTERED",
    )


def assess_requirement_clarity(
    objective: str,
    *,
    acceptance_criteria: Sequence[str] = (),
    scope_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Evaluate whether a user's requirement is clear enough to draft a 7-field scope card.

    Intentionally conservative: an incomplete or vague one-liner MUST ask clarifying
    questions before generating a pending scope card, and never triggers edits.
    """
    cleaned_obj = " ".join(objective.split()).strip()
    cleaned_acc = [item.strip() for item in acceptance_criteria if item and item.strip()]
    cleaned_scope = [item.strip() for item in scope_paths if item and item.strip()]
    questions: list[str] = []
    if not cleaned_obj:
        questions.append("请先说明本次要达成的具体目标（改什么行为、解决什么问题）。")
    elif len(cleaned_obj) < 8 or any(cleaned_obj == marker for marker in _VAGUE_OBJECTIVE_MARKERS):
        questions.append(
            f"当前需求表述较笼统（“{cleaned_obj}”），请明确具体要调整的模块、输入输出或故障现象。"
        )
    if not cleaned_acc:
        questions.append("请确认可机判的验收标准（例如预期命令退出码、测试通过或具体可核验结果）。")
    if not cleaned_scope:
        questions.append("请确认允许修改的文件或模块范围，以及是否涉及安全回路或敏感边界。")
    return {
        "needs_clarification": bool(questions),
        "ready_for_scope_draft": not questions,
        "questions": questions,
    }


def _binding_identity(
    control_root: Path,
    project_id: str,
    project_root: Path,
    *,
    slot: Path | None,
) -> str:
    """Compute a tamper-evident binding digest for one explicitly selected project and personal ledger slot.

    Uses the full resolved personal slot path inside the SHA-256 input (never emitted verbatim)
    so two OS user profiles that both registered the same checkout directory cannot share or
    cross-read each other's personal ledger.
    """
    parts = [
        f"control={os.path.normcase(str(control_root.resolve()))}",
        f"project_id={project_id}",
        f"project_root={os.path.normcase(str(project_root.resolve()))}",
    ]
    if slot is not None:
        parts.append(f"slot_root={os.path.normcase(str(slot.resolve()))}")
        git_identity = (
            rebound_git_identity(slot) if project_root == control_root else local_child_git_identity(slot, project_id)
        )
        if git_identity:
            parts.append(f"managed_git={git_identity}")
    else:
        parts.append(f"checkout={checkout_identity(project_root)}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:24]


def _discover_project_docs(project_root: Path, control_root: Path) -> list[str]:
    """Collect bounded, project-local entry files to read first (zero sibling directory access)."""
    candidates = (
        "README.md",
        "pyproject.toml",
        ".copier-answers.yml",
        ".plc.json",
        "02_PLC程序/PLC_ST/00_程序方案",
        "docs",
    )
    found: list[str] = []
    for rel in candidates:
        target = project_root / rel
        if not target.exists():
            continue
        if target.is_file():
            found.append(target.relative_to(control_root).as_posix())
        elif target.is_dir():
            for child in sorted(target.iterdir()):
                if child.is_file() and child.suffix.lower() in {".md", ".json", ".yml", ".yaml", ".toml"}:
                    found.append(child.relative_to(control_root).as_posix())
                    if len(found) >= 12:
                        return found
        if len(found) >= 12:
            return found
    return found


class AgentOnboardService:
    """Project-isolated read-only onboarding without global workspace snapshot scans."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        control_root: str | Path | None = None,
    ) -> None:
        self._workspace_root = Path(workspace_root).resolve()
        self._control_root = Path(control_root or workspace_root).resolve()
        if not self._workspace_root.is_dir():
            raise AgentOnboardError(f"工作区目录不存在：{self._workspace_root}")
        if not self._control_root.is_dir():
            raise AgentOnboardError(f"控制根目录不存在：{self._control_root}")

    def _single_unambiguous_project_id(self) -> str:
        """Resolve an implicit project ID ONLY when the workspace unambiguously has exactly one project."""
        registry = self._control_root / REGISTRY
        if registry.is_file():
            try:
                data = json.loads(registry.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise AgentOnboardError(f"工作区项目登记表无法读取：{error}") from error
            projects = data.get("projects") if isinstance(data, dict) else None
            if not isinstance(projects, list):
                raise AgentOnboardError("工作区项目登记表格式无效。")
            active = [
                str(item.get("project_id", "")).strip()
                for item in projects
                if isinstance(item, dict)
                and str(item.get("status", "")).strip() != "deleted"
                and str(item.get("project_id", "")).strip()
            ]
            if len(active) == 1:
                return active[0]
            if len(active) > 1:
                raise AgentOnboardError(
                    f"工作空间包含 {len(active)} 个已登记项目，缺少明确项目编号；"
                    "请由当前驾驶舱窗口选中具体项目后传入 --project-id。"
                )
            raise AgentOnboardError("工作空间登记表中没有可用项目。")

        try:
            slot = personal_state_root(self._control_root)
        except PersonalWorkspaceError as error:
            raise AgentOnboardError(str(error)) from error
        if slot is None:
            raise _personal_project_not_registered()
        child_ids = active_local_ids(slot)
        if child_ids:
            raise AgentOnboardError(
                f"当前个人工作空间下已登记多个本地项目（共 {len(child_ids) + 1} 项），"
                "缺少明确项目编号；请由驾驶舱选中目标项目后传入 --project-id。"
            )
        return f"LOCAL-{slot.name[:16].upper()}"

    def _resolve_single_project(
        self, project_id: str, *, expect_identity: str = "",
        personal_handoff: bool = False, team_handoff: bool = False,
    ) -> tuple[WorkspaceContext, Path, Path | None, str]:
        """Resolve ONLY the requested project without touching or validating sibling projects."""
        expected = expect_identity.strip()
        team_source = team_handoff or bool(_TEAM_HANDOFF_ID.fullmatch(expected))
        personal_source = personal_handoff or bool(_PERSONAL_HANDOFF_ID.fullmatch(expected))
        if personal_source and team_source:
            raise AgentOnboardError("交接入口只能指定一种登记来源。请从原工程中心重新复制入口。")
        if (personal_handoff or team_source) and not (project_id.strip() and expected):
            raise AgentOnboardError("交接入口须同时提供项目编号与绑定身份。请从原工程中心重新复制入口。")
        if expected and not (team_source or personal_source):
            raise _handoff_source_unavailable()
        selected = project_id.strip() or self._single_unambiguous_project_id()
        has_team_registry = os.path.lexists(self._control_root / REGISTRY)
        use_team_registry = team_source or (has_team_registry and not personal_source)
        ambiguous_legacy = not (personal_source or use_team_registry) and bool(project_id.strip())
        try:
            slot = None if use_team_registry else personal_state_root(self._control_root)
            if slot is not None:
                owner = enclosing_personal_workspace(self._control_root)
                if owner is not None:
                    raise PersonalWorkspaceError(f"上级目录 {owner} 也已登记，请核对原控制根。")
        except PersonalRegistrationAccessError as error:
            if personal_source:
                raise _personal_registration_unavailable() from error
            if ambiguous_legacy:
                raise _handoff_source_unavailable() from error
            raise AgentOnboardError(str(error)) from error
        except PersonalWorkspaceError as error:
            raise AgentOnboardError(str(error)) from error
        if slot is None and personal_source:
            raise _personal_registration_unavailable()
        if slot is None and ambiguous_legacy:
            raise _handoff_source_unavailable()
        require_personal = personal_source or (not has_team_registry and slot is not None)
        try:
            context = WorkspaceContextService(
                str(self._control_root),
                execution_root=str(self._workspace_root),
            ).resolve(
                project_id=selected, start_path=self._control_root,
                require_personal=require_personal, require_team=use_team_registry,
            )
        except (WorkspaceContextError, PersonalWorkspaceError, OSError, ValueError) as error:
            if require_personal and (
                isinstance(error, PersonalRegistrationAccessError)
                or isinstance(error.__cause__, PersonalRegistrationAccessError)
            ):
                raise _personal_registration_unavailable() from error
            raise AgentOnboardError(str(error)) from error

        project_root = (self._control_root / context.subject.path).resolve()
        if not project_root.is_dir():
            raise AgentOnboardError(f"已登记项目目录不存在：{context.subject.path}")
        try:
            identity = _binding_identity(self._control_root, context.subject_project_id, project_root, slot=slot)
        except PersonalRegistrationAccessError as error:
            if context.subject.source == "personal-workspace":
                raise _personal_registration_unavailable() from error
            raise AgentOnboardError(str(error)) from error
        except (PersonalWorkspaceError, OSError) as error:
            raise AgentOnboardError("无法核验项目目录身份，请在工程中心核对原工程。") from error
        return context, project_root, slot, identity

    @staticmethod
    def _team_handoff_evidence(
        project_identity: str, store: ContinuityStore,
        displayed_workspace_ledger: tuple[str, ...] | None = None,
    ) -> tuple[str, bool]:
        source, evidence = store.handoff_ledger_evidence()
        if displayed_workspace_ledger is not None and (source != "workspace" or evidence != displayed_workspace_ledger):
            raise AgentOnboardError(
                "无法确认此窗口展示的原账本仍可用。请核对原账本后重新打开驾驶舱，再复制入口。",
                reason_code="TEAM_LEDGER_CHANGED",
            )
        material = json.dumps([project_identity, source, *evidence], ensure_ascii=False)
        digest = hashlib.sha256(material.encode()).hexdigest()[:24]
        return f"team-{source}:{digest}", evidence[-1] != "absent"

    def _handoff_identity(
        self, base_identity: str, *, team_project: bool, expected: str = "",
        opened_store: ContinuityStore | None = None, selected_slot: Path | None = None,
        displayed_workspace_ledger: tuple[str, ...] | None = None,
    ) -> tuple[str, IntakeStore | None, bool]:
        """Compare the copied identity before reading from exactly the selected ledger."""
        if not team_project:
            identity = f"personal:{base_identity}"
            # An explicitly personal command already supplied its source before this digest format.
            if expected and expected not in (identity, base_identity):
                raise _binding_identity_mismatch()
            return expected or identity, None, False
        source: Literal["workspace", "personal"] | None = "personal" if selected_slot is not None else None
        if expected:
            match = _TEAM_HANDOFF_ID.fullmatch(expected)
            if match is None:
                raise _handoff_source_unavailable()
            source = "personal" if match.group(1) == "personal" else "workspace"
        try:
            read_store = None if opened_store is not None else IntakeStore(
                self._control_root, _handoff_ledger_source=source,
            )
            store = opened_store or read_store
            assert store is not None
            if store.workspace_root != self._control_root:
                raise AgentOnboardError("原驾驶舱的账本与当前工程不符，请核对原工程。")
            if selected_slot is not None and not store.db_path.is_relative_to(selected_slot):
                raise _team_ledger_unavailable()
            identity, has_ledger = self._team_handoff_evidence(base_identity, store, displayed_workspace_ledger)
            if expected and expected != identity:
                raise _binding_identity_mismatch()
            if expected and has_ledger:
                with personal_registration_access(), store.db_path.open("rb"):
                    pass  # Verify read access only after proving the original ledger binding.
            return identity, read_store, has_ledger
        except (PersonalRegistrationAccessError, PermissionError, PathAccessDeniedError) as error:
            raise _team_ledger_unavailable() from error
        except (ContinuityStoreError, PersonalWorkspaceError, OSError, ControlRootGuardError) as error:
            if isinstance(error.__cause__, (PersonalRegistrationAccessError, PermissionError, PathAccessDeniedError)):
                raise _team_ledger_unavailable() from error
            raise AgentOnboardError("无法核验原账本，请在原驾驶舱窗口核对账本。", reason_code="TEAM_LEDGER_UNVERIFIED") from error

    def build_handoff(
        self, project_id: str, *, cli_argv: Sequence[str],
        opened_store: ContinuityStore | None = None,
        selected_team: bool | None = None, selected_slot: Path | None = None,
        displayed_workspace_ledger: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Build an explicit current-window handoff payload bound to one registered project."""
        requested = project_id.strip()
        if not requested:
            raise AgentOnboardError("请先在驾驶舱中选择一个已登记项目，再复制入门入口。")
        context, project_root, slot, base_identity = self._resolve_single_project(requested)
        team_project = context.subject.source != "personal-workspace"
        if (selected_team is not None and selected_team != team_project
                or displayed_workspace_ledger is not None and not team_project
                or not team_project and selected_slot is not None and selected_slot != slot):
            raise AgentOnboardError("当前登记来源或身份与工程中心选择不符，请核对原工程。")
        identity, _, _ = self._handoff_identity(
            base_identity, team_project=team_project, opened_store=opened_store,
            selected_slot=selected_slot if team_project else None,
            displayed_workspace_ledger=displayed_workspace_ledger,
        )
        source_flag = "--team-handoff" if team_project else "--personal-handoff"
        argv = [
            *cli_argv,
            "agent",
            "onboard",
            "--project-id",
            context.subject_project_id,
            "--expect-identity",
            identity,
            source_flag,
            "--json",
        ]
        clarify_argv = [
            *cli_argv,
            "agent",
            "clarify",
            "--project-id",
            context.subject_project_id,
            "--expect-identity",
            identity,
            source_flag,
            "--objective",
            "<用户需求原文>",
            "--json",
        ]
        instruction = (
            f"请接入我在驾驶舱中已选定的项目 {context.subject_project_id}（{context.subject.name}），"
            "先选择最下方只读入门体检命令的输出格式并执行一次（不要修改任何文件、不要自建工单或工位）。\n"
            "规则：\n"
            "1. 获取正式报告时，仅将末行参数数组最后的 --json 换成 --report，保留项目、身份和其余参数。"
            "直接交付驾驶舱输出的 Markdown 正文，不改写。模型解读另列，不改变事实或授权。"
            "机器读取保留 --json。仅读取此项目的体检结果与列出的文档，停下等我提需求；\n"
            "2. 纯只读盘点或架构问答（严格零写盘、不建工单、不开工位）可在仅读取本项目文件后直接回答。\n"
            "   - 原单、原工位与断点仅供只读找回。RESUME_WORKSTATION / FIX_AND_RESUBMIT 是账本记录。"
            "仅当本次体检无阻断、resume_check 为 VERIFIED（报告 §2 有续办指引）且经我明确确认时，"
            "才可按原批准范围接续未完步骤。否则停下核验，不改文件、不写断点、不交件。"
            "原范围内无需对该原单重跑新需求澄清闸门，不新建工单、不重做已完成断点。\n"
            "   - 凡提出新变更需求、扩大原批准范围或起草新待批范围卡，必须先运行只读澄清闸门命令（填写 --objective / --acceptance / --scope）：\n"
            + json.dumps(clarify_argv, ensure_ascii=False)
            + "\n   若返回 ASK_CLARIFYING_QUESTIONS，先向我追问。若返回 REVIEW_SCOPE_SPECIFICATIONS，报告规范缺项并停在范围卡阶段；\n"
            "3. 若体检报绑定身份不符、缺项阻断或冲突，原样报告并停下，不猜测或切到其他项目。\n"
            + json.dumps(argv, ensure_ascii=False)
        )
        return {
            "schema_version": HANDOFF_SCHEMA_VERSION,
            "project_id": context.subject_project_id,
            "project_name": context.subject.name,
            "project_root": str(project_root),
            "workspace_root": str(self._workspace_root),
            "control_root": str(self._control_root),
            "binding_identity": identity,
            "command": argv,
            "clarify_command_template": clarify_argv,
            "clipboard_text": instruction,
        }

    def clarify(
        self,
        *,
        project_id: str = "",
        expect_identity: str = "",
        personal_handoff: bool = False,
        team_handoff: bool = False,
        objective: str = "",
        acceptance_criteria: Sequence[str] = (),
        scope_paths: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Project-bound read-only requirement clarity gate before submitting any pending scope card."""
        observed_at = datetime.now(UTC).isoformat()
        context, project_root, _slot, base_identity = self._resolve_single_project(
            project_id, expect_identity=expect_identity, personal_handoff=personal_handoff, team_handoff=team_handoff,
        )
        identity, team_store, _team_ledger_present = self._handoff_identity(
            base_identity, team_project=context.subject.source != "personal-workspace", expected=expect_identity.strip(),
        )
        active_approved_mission = self._read_single_resumable_mission(
            context.subject_project_id,
            has_conflicts=bool(context.conflicts) or self._workspace_root != self._control_root,
            store=team_store,
            workspace_ledger=identity.startswith("team-workspace:"),
            project_root=project_root,
        )
        assessment = assess_requirement_clarity(
            objective,
            acceptance_criteria=acceptance_criteria,
            scope_paths=scope_paths,
        )
        questions = list(assessment["questions"])
        validated_scopes: list[str] = []
        scope_path_errors = False
        for raw_scope in scope_paths:
            cleaned = raw_scope.strip().replace("\\", "/")
            if not cleaned:
                continue
            scope_p = Path(cleaned)
            if scope_p.is_absolute() or ".." in scope_p.parts:
                scope_path_errors = True
                questions.append(f"拟修改范围路径越界或为绝对路径（“{cleaned}”），请改用本项目内的相对路径。")
                continue
            parts_lower = {part.lower() for part in scope_p.parts}
            if ".git" in parts_lower:
                scope_path_errors = True
                questions.append(
                    f"拟修改路径“{cleaned}”属于 Git 仓库元数据，不能作为 Agent 施工范围。"
                    "若工程尚无本地 Git，请由本人在驾驶舱「工程中心 → 转为受管 Git 工程…」完成初始化（无需先绑定规范库）并确认首次基线提交。"
                )
                continue
            if ".auto-pm" in parts_lower:
                scope_path_errors = True
                questions.append(f"拟修改路径“{cleaned}”属于驾驶舱受控账本元数据，不能作为 Agent 施工范围。")
                continue
            candidate = (self._control_root / scope_p).resolve()
            if not candidate.is_relative_to(project_root):
                scope_path_errors = True
                questions.append(
                    f"拟修改路径“{cleaned}”不在已绑定项目 {context.subject_project_id} 目录内，请确认准确范围。"
                )
                continue
            validated_scopes.append(cleaned)

        needs_clarification = bool(questions)
        specifications = inspect_project_specifications(
            self._control_root,
            scope_spec_domains(context.subject.stack, business_type=context.subject.business_type),
            project_root=project_root,
        )
        ready_to_draft = not needs_clarification and specifications["verification"] == "verified"
        if scope_path_errors:
            stage, next_action = "clarification_required", "ASK_CLARIFYING_QUESTIONS"
        elif specifications["verification"] != "verified":
            stage, next_action = "scope_specification_required", "REVIEW_SCOPE_SPECIFICATIONS"
        elif needs_clarification:
            stage, next_action = "clarification_required", "ASK_CLARIFYING_QUESTIONS"
        else:
            stage, next_action = "ready_for_scope_draft", "SUBMIT_PENDING_SCOPE_CARD"
        return {
            "schema_version": CLARIFY_SCHEMA_VERSION,
            "read_only": True,
            "observed_at": observed_at,
            "project": {
                "project_id": context.subject_project_id,
                "name": context.subject.name,
                "binding_identity": identity,
            },
            "stage": stage,
            "next_action": next_action,
            "needs_clarification": needs_clarification,
            "ready_for_scope_draft": ready_to_draft,
            "specifications": specifications,
            "questions": questions,
            "validated_scope_paths": validated_scopes,
            **(
                {"active_approved_mission": active_approved_mission}
                if active_approved_mission is not None
                else {}
            ),
            "protocol": {
                "must_ask_user_before_scope_card": True,
                "no_edits_before_scope_approval": True,
                "no_run_lease_worktree_before_approval": True,
            },
        }

    def _read_single_resumable_mission(
        self,
        project_id: str,
        *,
        has_conflicts: bool,
        store: IntakeStore | None = None,
        workspace_ledger: bool = False,
        project_root: Path | None = None,
    ) -> dict[str, Any] | None:
        """Find an original approval and checkpoint, never infer current execution permission."""
        if has_conflicts:
            return None
        ledger_present, orders, ledger_err = self._inspect_ledger(
            project_id, store=store, workspace_ledger=workspace_ledger, project_root=project_root,
        )
        if not ledger_present or ledger_err or orders["parked_missions"]:
            return None
        active_missions = orders["active_missions"]
        if len(active_missions) != 1:
            return None
        m = active_missions[0]
        if (
            m["resume_action"] not in {"RESUME_WORKSTATION", "FIX_AND_RESUBMIT"}
            or not m["run_id"]
            or not m["checkpoint_id"]
            or not m["workstation_path"]
            or not m["scope_paths"]
        ):
            return None
        if m["approved_specifications"] and m["specification_verification"] == "unverified":
            return None
        return {
            "mission_id": m["mission_id"],
            "request_id": m["request_id"],
            "change_id": m["change_id"],
            "run_id": m["run_id"],
            "checkpoint_id": m["checkpoint_id"],
            "checkpoint_summary": m["checkpoint_summary"],
            "workstation_path": m["workstation_path"],
            "workstation_owner": m["workstation_owner"],
            "scope_paths": m["scope_paths"],
            "declared_dirty_paths": m["declared_dirty_paths"],
            "acceptance_criteria": m["acceptance_criteria"],
            "resume_action": m["resume_action"],
            "note": (
                "原单和断点仅供只读找回。原批准范围内无需重走新需求澄清或新建工单。"
                "请先核对原单的当前体检结果，未核验或有阻断时停下等待。新需求或扩大范围仍需澄清。"
            ),
        }

    def _inspect_ledger(
        self,
        project_id: str,
        *,
        store: IntakeStore | None = None,
        workspace_ledger: bool = False,
        project_root: Path | None = None,
    ) -> tuple[bool, dict[str, Any], str]:
        """Read ONLY project_id's records if continuity.db already exists; never create a DB."""
        store = store or IntakeStore(self._control_root)
        empty_orders: dict[str, Any] = {
            "zero_orders": True,
            "raw_notes": [],
            "triage_items": [],
            "pending_scope_cards": [],
            "active_missions": [],
            "waiting_missions": [],
            "acceptance_pending_missions": [],
            "parked_missions": [],
            "confirmed_intent_role": "",
        }
        try:
            store.require_current_desktop_format()
            if not os.path.lexists(store.db_path):
                return False, empty_orders, ""
            boards = store.list_missions_by_board(project_id, closed_limit=3)
            pending_cards = store.list_pending_planning_scope_cards(project_id)
            open_notes = store.list_notes(project_id, (NoteStatus.RAW,))
            open_items = store.list_items(project_id, OPEN_INTAKE_STATUSES)

            def canonical_run_owner(run: RunItem) -> str:
                executor = run.executor_id.strip()
                if not executor:
                    return ""
                if ":" in executor or not run.adapter:
                    return executor
                return f"{run.adapter}:{executor}"

            def ledger_facade() -> PmFacadeService:
                changes = decisions = orchestrator = None
                if workspace_ledger:
                    # Use the workspace approval files and already verified store.
                    changes = ChangeService(str(self._control_root))
                    decisions = DecisionService(self._control_root)
                    supervisor = ExecutionSupervisorService(
                        self._control_root, execution=ContinuityExecutionService(self._control_root, store=store),
                    )
                    orchestrator = LocalExecutionOrchestrator(
                        self._control_root, execution_root=self._workspace_root, store=store, supervisor=supervisor,
                    )
                return PmFacadeService(
                    self._control_root, execution_root=self._workspace_root, store=store,
                    change_service=changes, decision_service=decisions, local_orchestrator=orchestrator,
                )

            def acceptance_evidence_current(mission: Mission) -> bool:
                try:
                    return ledger_facade().acceptance_gate_reason(mission.mission_id) == ""
                except (PmFacadeError, ContinuityStoreError, sqlite3.Error, OSError, ValueError):
                    return False

            def mission_row(mission: Mission) -> dict[str, Any]:
                raw_intent = store.get_execution_intent("desk:" + mission.mission_id)
                runs: tuple[RunItem, ...] = (
                    store.list_runs(mission.root_work_id, include_terminal=True)
                    if mission.root_work_id
                    else ()
                )
                terminal = {RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED}
                latest_run: RunItem | None = (
                    next((item for item in runs if item.state not in terminal), None)
                    or next((item for item in runs if item.state is not RunState.CANCELLED), None)
                    or (runs[0] if runs else None)
                )
                intent = (
                    raw_intent
                    if raw_intent is not None
                    and (
                        latest_run is None
                        or not raw_intent.receipt.run_id
                        or raw_intent.receipt.run_id == latest_run.run_id
                    )
                    else None
                )
                # Never publish reserved intent Run ID/path as a live workstation before a Run exists.
                run_id = latest_run.run_id if latest_run is not None else ""
                checkpoint = store.latest_checkpoint(run_id) if run_id else None
                workstation_path = latest_run.worktree_path if latest_run is not None else ""
                workstation_branch = (
                    intent.receipt.branch_name
                    if (latest_run is not None and intent is not None)
                    else ""
                )
                workstation_owner = (
                    intent.receipt.owner_id
                    if intent is not None
                    else (canonical_run_owner(latest_run) if latest_run is not None else "")
                )
                if mission.state in (MissionState.ACCEPTED, MissionState.CLOSED):
                    ws_status = "已人工签收"
                    resume_action = "COMPLETED"
                elif mission.state is MissionState.ACCEPTANCE_PENDING:
                    if acceptance_evidence_current(mission):
                        ws_status = "品控已通过，待人工签收"
                        resume_action = "AWAIT_HUMAN_ACCEPTANCE"
                    else:
                        ws_status = "已交件，待品控复核"
                        resume_action = "REVERIFY_SUBMISSION"
                elif mission.state is MissionState.ACTIVE:
                    if latest_run is not None and latest_run.state in (
                        RunState.FAILED,
                        RunState.BLOCKED,
                    ):
                        ws_status = "已交件，独立品控阻塞"
                        resume_action = "FIX_AND_RESUBMIT"
                    elif latest_run is not None and latest_run.state is RunState.VERIFYING:
                        ws_status = "已交件，独立品控未通过／待复核"
                        resume_action = "FIX_AND_RESUBMIT"
                    elif latest_run is not None and latest_run.state is RunState.READY and intent is not None:
                        ws_status = "工位已准备，待领单"
                        resume_action = "RETRY_CLAIM"
                    elif latest_run is not None:
                        ws_status = "工位已开"
                        resume_action = "RESUME_WORKSTATION"
                    elif intent is not None:
                        ws_status = "领单未完成，请沿原单重试领取"
                        resume_action = "RETRY_CLAIM"
                    else:
                        ws_status = "待领单"
                        resume_action = "CLAIM_ORDER"
                elif mission.state is MissionState.AWAITING_APPROVAL:
                    ws_status = "待领单"
                    resume_action = "AWAIT_FOCUS"
                elif mission.state is MissionState.PARKED:
                    ws_status = "工位已搁置"
                    resume_action = "RESUME_PARKED"
                else:
                    ws_status = "工位阻塞，待决策"
                    resume_action = "REVIEW_BLOCKED"
                binding = store.planning_request_for_mission(mission)
                request_id = binding[0] if binding else ""
                facade = ledger_facade()
                check_station = mission.state in {MissionState.ACTIVE, MissionState.PARKED}
                card, issue = facade.handoff_evidence(mission, latest_run if check_station else None)
                if binding and card is None and not issue:
                    # Direct historical approvals can predate submitted scope card revisions.
                    try:
                        card = store.get_submitted_planning_scope_card(*binding).card
                    except ContinuityStoreError:
                        card = None
                evidence = order_specification_evidence(
                    self._control_root,
                    card.spec_sources if card else (),
                    card.spec_content_sha256 if card else (),
                    project_root=project_root,
                )
                approved_scope_paths = list(mission.authority.scope_paths)
                declared_dirty_paths = list(mission.authority.routing.declared_dirty_paths)
                approved_acceptance = list(mission.acceptance_criteria)
                if check_station and issue:
                    ws_status = issue
                    resume_action = "REVIEW_HANDOFF_EVIDENCE"
                    workstation_path = workstation_branch = ""
                    approved_scope_paths = []
                    declared_dirty_paths = []
                    approved_acceptance = []
                elif (evidence["approved_specifications"] and evidence["specification_verification"] == "unverified"
                      and resume_action in {"CLAIM_ORDER", "RETRY_CLAIM", "RESUME_WORKSTATION", "FIX_AND_RESUBMIT",
                                            "RESUME_PARKED"}):
                    resume_action = "REVIEW_ORDER_SPECIFICATIONS"
                return {
                    "mission_id": mission.mission_id,
                    "request_id": request_id,
                    "change_id": mission.authority.change_id,
                    "title": mission.title,
                    "objective": mission.objective,
                    "state": mission.state.value,
                    "run_id": run_id,
                    "checkpoint_id": checkpoint.checkpoint_id if checkpoint else "",
                    "checkpoint_summary": checkpoint.summary if checkpoint else "",
                    **evidence,
                    "scope_paths": approved_scope_paths,
                    "declared_dirty_paths": declared_dirty_paths,
                    "acceptance_criteria": approved_acceptance,
                    "workstation_path": workstation_path,
                    "workstation_branch": workstation_branch,
                    "workstation_owner": workstation_owner,
                    "workstation_status": ws_status,
                    "resume_action": resume_action,
                }

            active_missions: list[dict[str, Any]] = []
            waiting_missions: list[dict[str, Any]] = []
            acceptance_pending: list[dict[str, Any]] = []
            parked_missions: list[dict[str, Any]] = []
            confirmed_role = ""
            for mission in boards.active:
                active_missions.append(mission_row(mission))
                intent = store.get_execution_intent("desk:" + mission.mission_id)
                if intent is not None and not confirmed_role:
                    confirmed_role = intent.receipt.role.value
            for mission in boards.waiting:
                row = mission_row(mission)
                if mission.state is MissionState.ACCEPTANCE_PENDING:
                    acceptance_pending.append(row)
                else:
                    waiting_missions.append(row)
            for parked_entry in boards.parked:
                row = mission_row(parked_entry.mission)
                row["checkpoint_id"] = parked_entry.park.checkpoint_id
                row["checkpoint_summary"] = parked_entry.checkpoint_summary
                parked_missions.append(row)
            candidates = [*active_missions, *parked_missions]
            if len(candidates) > 1:
                for candidate in candidates:
                    if candidate["resume_action"] != "REVIEW_HANDOFF_EVIDENCE":
                        candidate["resume_action"] = "CONFIRM_ORIGINAL_MISSION"
                    candidate["workstation_path"] = ""
            pending_list = [
                {
                    "request_id": item.card.request_id,
                    "plan_hash": item.card.plan_hash,
                    "objective": item.objective,
                    "revision": item.revision,
                    "approval_stage": item.approval_stage.value,
                }
                for item in pending_cards
                if not item.superseded
            ]
            notes_list = [
                {
                    "note_id": n.note_id,
                    "request_id": n.request_id,
                    "title": n.title,
                    "status": n.status.value,
                }
                for n in open_notes
            ]
            items_list = [
                {
                    "item_id": i.item_id,
                    "request_id": i.request_id,
                    "title": i.title,
                    "status": i.status.value,
                }
                for i in open_items
            ]
            zero = not any(
                (
                    notes_list,
                    items_list,
                    pending_list,
                    active_missions,
                    waiting_missions,
                    acceptance_pending,
                    parked_missions,
                )
            )
            return (
                True,
                {
                    "zero_orders": zero,
                    "raw_notes": notes_list,
                    "triage_items": items_list,
                    "pending_scope_cards": pending_list,
                    "active_missions": active_missions,
                    "waiting_missions": waiting_missions,
                    "acceptance_pending_missions": acceptance_pending,
                    "parked_missions": parked_missions,
                    "confirmed_intent_role": confirmed_role,
                },
                "",
            )
        except (ContinuityStoreError, sqlite3.Error, OSError, ValueError) as error:
            return os.path.lexists(store.db_path), {**empty_orders, "zero_orders": None}, f"当前项目连续性账本无法安全读取（未尝试修复或重建）：{error}"
        finally:
            store.close_read_snapshot()

    def _resolve_stage_and_role(
        self,
        *,
        stack: str,
        business_type: str = "",
        conflicts: Sequence[str],
        orders: dict[str, Any],
    ) -> tuple[str, str, dict[str, Any], str]:
        """Select lifecycle stage, conservative next_action, and stage+assignment role guidance."""
        role_service = RolePackService(workspace_root=self._control_root, allow_bundled=True)
        business_role_id = claim_role(stack, business_type)[0] if business_type else ""
        stack_role_id = ""
        if stack and stack != "unknown":
            try:
                stack_role_id = execution_role_for_stack(stack).value
            except ValueError:
                stack_role_id = ""

        if conflicts:
            stage = "conflict"
            next_action = "RESOLVE_CONFLICTS"
            chosen_role = "product-pm"
            basis = "conflict_governance"
        elif len(orders["active_missions"]) + len(orders["parked_missions"]) > 1:
            stage, next_action = "handoff_review", "CONFIRM_ORIGINAL_MISSION"
            chosen_role, basis = "product-pm", "confirm_original_mission"
        elif any(row["resume_action"] == "REVIEW_HANDOFF_EVIDENCE"
                 for row in (*orders["active_missions"], *orders["parked_missions"])):
            stage, next_action = "handoff_review", "REVIEW_HANDOFF_EVIDENCE"
            chosen_role, basis = "product-pm", "missing_handoff_evidence"
        elif orders["acceptance_pending_missions"]:
            stage = "acceptance_pending"
            needs_reverify = any(
                m.get("resume_action") == "REVERIFY_SUBMISSION"
                for m in orders["acceptance_pending_missions"]
            )
            next_action = "REVERIFY_SUBMISSION" if needs_reverify else "AWAIT_HUMAN_ACCEPTANCE"
            chosen_role = "test-engineer"
            basis = "stage_verification_review"
        elif orders["active_missions"]:
            awaiting_claim = any(m["resume_action"] in {"CLAIM_ORDER", "RETRY_CLAIM"}
                                 for m in orders["active_missions"])
            stage = "mission_waiting" if awaiting_claim else "active_execution"
            needs_retry_claim = any(
                m.get("resume_action") == "RETRY_CLAIM" for m in orders["active_missions"]
            )
            next_action = "RETRY_ORIGINAL_CLAIM" if needs_retry_claim else "RESUME_ACTIVE_MISSION"
            if awaiting_claim and not needs_retry_claim:
                next_action = "CLAIM_ORDER"
            if any(m.get("resume_action") == "REVIEW_ORDER_SPECIFICATIONS" for m in orders["active_missions"]):
                next_action = "REVIEW_ORDER_SPECIFICATIONS"
            elif any(m["resume_action"] == "REVIEW_EXECUTION_STACK" for m in orders["active_missions"]):
                stage, next_action = "handoff_review", "REVIEW_EXECUTION_STACK"
            if orders["confirmed_intent_role"]:
                chosen_role = str(orders["confirmed_intent_role"])
                basis = "confirmed_execution_intent"
            elif business_role_id:
                chosen_role = business_role_id
                basis = "active_mission_business_type"
            elif stack_role_id:
                chosen_role = stack_role_id
                basis = "active_mission_stack_fallback"
            else:
                chosen_role = "product-pm"
                basis = "active_mission_unassigned"
        elif orders["pending_scope_cards"]:
            stage = "scope_review"
            next_action = "AWAIT_SCOPE_APPROVAL"
            chosen_role = "product-pm"
            basis = "stage_scope_approval_review"
        elif orders["waiting_missions"]:
            stage = "mission_waiting"
            next_action = "REVIEW_WAITING_MISSION"
            chosen_role = "product-pm"
            basis = "stage_waiting_mission_review"
        elif orders["raw_notes"] or orders["triage_items"]:
            stage = "clarification"
            next_action = "CLARIFY_OR_PREPARE_SCOPE"
            chosen_role = "product-pm"
            basis = "stage_requirement_clarification"
        elif orders["parked_missions"]:
            stage = "parked"
            next_action = "RESUME_OR_NEW_REQUIREMENT"
            chosen_role = "product-pm"
            basis = "stage_parked_mission"
        else:
            stage = "zero_order"
            next_action = "AWAIT_REQUIREMENT"
            chosen_role = "product-pm"
            basis = "stage_zero_order_onboarding"

        role_info = role_service.describe_role(chosen_role)
        role_info["selection_basis"] = basis
        role_info["stage"] = stage
        if business_role_id:
            role_info["business_execution_role"] = business_role_id
        role_info["stack_execution_role"] = stack_role_id or "unresolved"
        return stage, next_action, role_info, stack_role_id

    def _resume_check(
        self, project_id: str, row: dict[str, Any], team_store: IntakeStore | None,
    ) -> str:
        """Use the existing read-only desk decision. Never claim, renew or print desk data."""
        if not all(row[key] for key in (
            "request_id", "run_id", "workstation_path", "scope_paths", "acceptance_criteria",
        )):
            return "UNVERIFIED"
        try:
            mode = studio_mode(self._control_root)
            if mode != "ACTIVE":
                return "PAUSED" if mode == "PAUSED" else "UNVERIFIED"
            desk = AgentDeskService(self._control_root)
            if team_store is not None and desk.store.db_path != team_store.db_path:
                return "UNVERIFIED"
            try:
                current = desk.act("orient", project_id=project_id, request_id=row["request_id"])
            finally:
                desk.store.close_read_snapshot()
            if current.get("next_action") == "REVIEW_EXPIRED_LEASE":
                return "REVIEW_EXPIRED_LEASE"
            if (
                current.get("next_action") == "SUBMIT"
                and current.get("mission_state") == "ACTIVE"
                and current.get("run_state") in {"RUNNING", "VERIFYING"}
                and current.get("project_id") == project_id
                and current.get("workstation") == row["workstation_path"]
                and f"manual:{current.get('provider')}" == row["workstation_owner"]
                and all(current.get(k) == row[k] for k in ("request_id", "mission_id", "run_id"))
                and all(list(current.get(k, ())) == row[k]
                        for k in ("scope_paths", "declared_dirty_paths", "acceptance_criteria"))
            ):
                return "VERIFIED"
        except (RuntimeError, OSError, ValueError, sqlite3.Error):
            # A refused or unavailable session must not hide already verified history.
            return "UNVERIFIED"
        return "UNVERIFIED"

    def onboard(
        self, *, project_id: str = "", expect_identity: str = "",
        personal_handoff: bool = False, team_handoff: bool = False,
    ) -> dict[str, Any]:
        """Run a pure read-only single-project onboarding check and return structured guidance."""
        observed_at = datetime.now(UTC).isoformat()
        context, project_root, slot, base_identity = self._resolve_single_project(
            project_id, expect_identity=expect_identity, personal_handoff=personal_handoff, team_handoff=team_handoff,
        )
        identity, team_store, team_ledger_present = self._handoff_identity(
            base_identity, team_project=context.subject.source != "personal-workspace", expected=expect_identity.strip(),
        )
        read_paths = [entry.path for entry in context.read_set]

        checks: list[dict[str, str]] = []
        conflicts: list[str] = list(context.conflicts)

        def add_check(
            check_id: str,
            label: str,
            scope: str,
            status: CheckStatus,
            summary: str,
        ) -> None:
            checks.append(
                {
                    "id": check_id,
                    "label": label,
                    "scope": scope,
                    "status": status,
                    "summary": summary,
                    "observed_at": observed_at,
                }
            )

        add_check(
            "project_binding",
            "项目登记与目录身份",
            context.subject_project_id,
            "pass",
            f"已定向绑定单个项目 {context.subject_project_id}（{context.subject.name}），来源：{context.subject.source}。",
        )

        if self._workspace_root != self._control_root:
            conflicts.append("当前调用目录与控制根不一致，隔离工位只用于执行，不能作控制根。")
            add_check(
                "control_root_identity",
                "控制根与运行身份",
                str(self._control_root),
                "blocked",
                "调用目录不是控制根，请回到原工作区根目录。",
            )
        elif context.conflicts:
            add_check(
                "control_root_identity",
                "控制根与运行身份",
                str(self._control_root),
                "blocked",
                "存在运行身份冲突：" + "；".join(context.conflicts),
            )
        else:
            add_check(
                "control_root_identity",
                "控制根与运行身份",
                str(self._control_root),
                "pass",
                "控制根身份一致，无运行漂移。",
            )

        has_git = (self._control_root / ".git").exists() or (project_root / ".git").exists()
        if has_git:
            from auto_pm.application.core.project_center import (
                HAS_COMMIT,
                NO_COMMIT,
                baseline_status,
            )

            git_root = self._control_root if (self._control_root / ".git").exists() else project_root
            git_baseline = baseline_status(git_root)
            if git_baseline == HAS_COMMIT:
                add_check(
                    "git_isolation_readiness",
                    "本地 Git 与隔离工位条件",
                    str(self._control_root),
                    "pass",
                    "已检测到本地 Git 及有效基线提交。创建隔离工位仍需原控制根的审批设置和对应工单批准。",
                )
            elif git_baseline == NO_COMMIT:
                add_check(
                    "git_isolation_readiness",
                    "本地 Git 与隔离工位条件",
                    str(self._control_root),
                    "warn",
                    "已检测到本地 Git，但当前分支尚无首次提交：只读体检、需求澄清与草稿可用；进入隔离工位施工前需先由本人在本地 Git 工具核对并确认首次基线提交。",
                )
            else:
                add_check(
                    "git_isolation_readiness",
                    "本地 Git 与隔离工位条件",
                    str(self._control_root),
                    "warn",
                    "已检测到本地 Git 标记，但基线提交未能核验：进入隔离工位施工前请先核对原控制根 Git 状态。",
                )
        else:
            add_check(
                "git_isolation_readiness",
                "本地 Git 与隔离工位条件",
                str(self._control_root),
                "warn",
                "当前为无 .git 普通目录：只读体检、需求澄清与草稿可用；进入隔离工位施工前需先由本人在驾驶舱「工程中心 → 转为受管 Git 工程…」完成初始化（无需先绑定规范库）并确认首次提交，开位失败时绝不回写原工程。",
            )

        ledger_present, orders, ledger_err = self._inspect_ledger(
            context.subject_project_id,
            store=team_store,
            workspace_ledger=identity.startswith("team-workspace:"),
            project_root=project_root,
        )
        if team_store is not None:
            try:
                current_identity, current_has_ledger = self._team_handoff_evidence(base_identity, team_store)
            except (ContinuityStoreError, PersonalWorkspaceError, OSError, ControlRootGuardError) as error:
                raise _team_ledger_unavailable() from error
            if current_identity != identity or ledger_present != team_ledger_present or current_has_ledger != ledger_present:
                raise _team_ledger_unavailable()
            if ledger_err:
                raise AgentOnboardError(
                    "无法安全核验原账本，请在原驾驶舱窗口核对账本。",
                    reason_code="TEAM_LEDGER_UNVERIFIED",
                )
        if ledger_err:
            conflicts.append(ledger_err)
            add_check(
                "ledger_and_orders",
                "项目连续性账本与工单",
                context.subject_project_id,
                "blocked",
                ledger_err,
            )
        elif orders["zero_orders"]:
            add_check(
                "ledger_and_orders",
                "项目连续性账本与工单",
                context.subject_project_id,
                "pass",
                "当前项目为零工单（" + ("账本尚无本工程活动记录" if ledger_present else "尚未初始化连续性账本，未写入任何文件") + "），可直接停等负责人提出需求。",
            )
        else:
            summary_parts = []
            _, stack_issue = claim_role(context.subject.stack, context.subject.business_type)
            if stack_issue:
                for row in (*orders["active_missions"], *orders["waiting_missions"]):
                    if (row["resume_action"] in {"CLAIM_ORDER", "AWAIT_FOCUS"}
                            and not row["run_id"] and not row.get("workstation_owner")
                            and not row.get("checkpoint_id") and not row.get("workstation_path")):
                        row["workstation_status"] = stack_issue
                        row["resume_action"] = "REVIEW_EXECUTION_STACK"
            if orders["acceptance_pending_missions"]:
                summary_parts.append(f"待人工签收 {len(orders['acceptance_pending_missions'])} 项")
            if orders["active_missions"]:
                summary_parts.append(f"当前焦点工单 {len(orders['active_missions'])} 项")
            if orders["pending_scope_cards"]:
                summary_parts.append(f"待审批范围卡 {len(orders['pending_scope_cards'])} 项")
            if orders["raw_notes"] or orders["triage_items"]:
                summary_parts.append(
                    f"待澄清/分诊原话 {len(orders['raw_notes']) + len(orders['triage_items'])} 项"
                )
            if orders["waiting_missions"]:
                summary_parts.append(f"待处理/阻断 Mission {len(orders['waiting_missions'])} 项")
            if orders["parked_missions"]:
                summary_parts.append(f"已搁置 Mission {len(orders['parked_missions'])} 项")
            candidates = [*orders["active_missions"], *orders["parked_missions"]]
            handoff_status: CheckStatus = "pass"
            if len(candidates) > 1:
                handoff_status = "warn"
                summary_parts.append("请本人确认具体原单")
            if any(item["resume_action"] == "REVIEW_EXECUTION_STACK" for item in candidates):
                handoff_status = "warn"
                summary_parts.append(stack_issue)
            if any(item["resume_action"] == "REVIEW_HANDOFF_EVIDENCE" for item in candidates):
                handoff_status = "blocked"
                summary_parts.append("请先核对原单列出的交接缺项")
            add_check(
                "ledger_and_orders",
                "项目连续性账本与工单",
                context.subject_project_id,
                handoff_status,
                "；".join(summary_parts) + "。",
            )

        proof = ApprovalProofService(self._control_root).cockpit_readiness()
        if proof.status == "BLOCKED":
            add_check("approval_proof", "审批人口令核验状态", str(self._control_root), "blocked", proof.reason)
        elif proof.status == "PIN_REQUIRED":
            add_check("approval_proof", "审批人口令核验状态", str(self._control_root), "pass", proof.reason)
        else:
            add_check(
                "approval_proof",
                "审批人口令核验状态",
                str(self._control_root),
                "warn",
                proof.reason
                or "尚未配置审批人口令；普通文件夹可先只读体检与草稿，进入受管审批与派工前建议登记审批人口令。",
            )

        specifications = inspect_project_specifications(
            self._control_root,
            scope_spec_domains(context.subject.stack, business_type=context.subject.business_type),
            project_root=project_root,
        )
        specifications["baseline"] = project_baseline(self._control_root, project_root, context.subject_project_id)
        handoff_specs = inspect_project_specifications(self._control_root, frozenset({"handoff"}), required=False)
        spec_check: CheckStatus = "unchecked"
        if specifications["verification"] == "verified":
            spec_check = "pass"
        elif specifications["source_status"] != "unbound":
            spec_check = "warn"
        add_check("spec_vault", "只读规范库绑定", "user-profile", spec_check, specification_summary(specifications))

        add_check(
            "remote_gates",
            "远端仓库与云端门禁",
            "remote",
            "unchecked",
            "只读入门体检不联网刷新远端，未核验 GitHub 连通性或远端门禁。",
        )

        docs = _discover_project_docs(project_root, self._control_root)
        stage, next_action, role_info, _stack_role = self._resolve_stage_and_role(
            stack=context.subject.stack,
            business_type=context.subject.business_type,
            conflicts=conflicts,
            orders=orders,
        )
        resume_check = ""
        if next_action == "RESUME_ACTIVE_MISSION":
            row = orders["active_missions"][0]
            if any(c["status"] == "blocked" for c in checks):
                resume_check = "BLOCKED"
            elif (
                row["resume_action"] not in {"RESUME_WORKSTATION", "FIX_AND_RESUBMIT"}
                or missing_handoff_evidence(row)
            ):
                resume_check = "UNVERIFIED"
            else:
                resume_check = self._resume_check(context.subject_project_id, row, team_store)
            if resume_check != "VERIFIED":
                next_action = "REVIEW_RESUME_CONDITIONS"

        read_boundary = (
            {
                "ledger_present": True,
                "mode": "ephemeral_temp_snapshot_cleaned",
                "workspace_and_ledger_mutated": False,
                "ephemeral_temp_snapshot_cleaned": True,
                "summary": (
                    "原工程目录与原连续性账本只读未修改；为避免 Windows SQLite WAL 锁冲突，"
                    "底层在系统临时目录创建一次性只读快照并在返回前清理，返回记录按 project_id 严格过滤。"
                ),
            }
            if ledger_present
            else {
                "ledger_present": False,
                "mode": "no_ledger_zero_io",
                "workspace_and_ledger_mutated": False,
                "ephemeral_temp_snapshot_cleaned": True,
                "summary": "当前项目尚未创建连续性账本，未写入任何文件，也未创建临时快照。",
            }
        )

        if ledger_err:
            read_boundary.update(mode="unreadable", summary=ledger_err)

        resume_pointers = {
            "pending_scope_cards": [
                {
                    "request_id": card["request_id"],
                    "plan_hash": card["plan_hash"],
                    "revision": card["revision"],
                    "objective": card["objective"],
                }
                for card in orders["pending_scope_cards"]
            ],
            "missions": [
                {
                    "mission_id": m["mission_id"],
                    "request_id": m["request_id"],
                    "change_id": m["change_id"],
                    "state": m["state"],
                    "run_id": m["run_id"],
                    "checkpoint_id": m["checkpoint_id"],
                    "checkpoint_summary": m["checkpoint_summary"],
                    "approved_specifications": m["approved_specifications"],
                    "specification_verification": m["specification_verification"],
                    **({"specification_evidence": m["specification_evidence"]} if "specification_evidence" in m else {}),
                    "scope_paths": m["scope_paths"],
                    "declared_dirty_paths": m["declared_dirty_paths"],
                    "acceptance_criteria": m["acceptance_criteria"],
                    "workstation_path": m["workstation_path"],
                    "workstation_owner": m["workstation_owner"],
                    "workstation_status": m["workstation_status"],
                    "resume_action": m["resume_action"],
                }
                for m in (
                    *orders["acceptance_pending_missions"],
                    *orders["active_missions"],
                    *orders["waiting_missions"],
                    *orders["parked_missions"],
                )
            ],
            "open_notes": [
                {"note_id": n["note_id"], "request_id": n["request_id"]}
                for n in orders["raw_notes"]
            ],
            "open_triage_items": [
                {"item_id": i["item_id"], "request_id": i["request_id"]}
                for i in orders["triage_items"]
            ],
        }

        return {
            "schema_version": SCHEMA_VERSION,
            "read_only": True,
            "read_boundary": read_boundary,
            "observed_at": observed_at,
            "project": {
                "project_id": context.subject_project_id,
                "name": context.subject.name,
                "stack": context.subject.stack,
                **({"business_type": context.subject.business_type} if context.subject.business_type else {}),
                "source": context.subject.source,
                "relative_root": context.subject.path,
                "project_root": str(project_root),
                "workspace_root": str(self._workspace_root),
                "control_root": str(self._control_root),
                "binding_identity": identity,
                "has_git": has_git,
                "managed_git": bool(slot and rebound_git_identity(slot)),
                "approval_readiness": proof.status,
            },
            "stage": stage,
            "next_action": next_action,
            **({"resume_check": resume_check} if resume_check else {}),
            "zero_orders": orders["zero_orders"],
            "orders": orders,
            "resume_pointers": resume_pointers,
            "specifications": specifications,
            "handoff_specifications": handoff_specs,
            "handoff_source": "ledger",
            "legacy_handoff_usage": "reference_only",
            "role": role_info,
            "checks": checks,
            "conflicts": conflicts,
            "suggested_docs": docs,
            "read_set": read_paths,
            "protocol": {
                "stop_and_wait_on_zero_order": True,
                "clarify_ambiguous_before_scope": True,
                "clarify_gate_command": "agent clarify",
                "no_edits_before_scope_approval": True,
                "no_write_fallback_to_main_project_on_worktree_failure": True,
                "no_auto_fix_or_network_refresh": True,
            },
        }
