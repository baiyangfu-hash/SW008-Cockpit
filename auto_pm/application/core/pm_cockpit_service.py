"""Fail-closed, read-only projection for the default boss cockpit."""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from auto_pm.application.core.approval_proof_service import ApprovalProofError, ApprovalProofService
from auto_pm.application.core.continuity_query_service import ContinuityQueryService
from auto_pm.application.core.first_claim import project_claim_role
from auto_pm.application.core.local_project_registration import local_children
from auto_pm.application.core.mission_admission import admission_verdict
from auto_pm.application.core.mission_switch_service import MissionSwitchError, MissionSwitchService
from auto_pm.application.core.personal_project import personal_project_mapping
from auto_pm.application.core.pm_closure_service import (
    ClosureCompletionState,
    PmClosureError,
    PmClosureService,
)
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.start_claim_review import unconfirmed_start_claim
from auto_pm.contracts.continuity import (
    CheckpointItem,
    RunItem,
    RunState,
    WorkItem,
    WorkState,
)
from auto_pm.contracts.continuity_query import validate_runtime_capabilities
from auto_pm.contracts.execution_adapter import (
    ExecutionActivity,
    ExecutionActivityStage,
    ExecutionFailureCode,
    WorktreeMode,
)
from auto_pm.contracts.mission import (
    OPEN_MISSION_SOFT_LIMIT,
    PARKED_STALE_DAYS,
    Mission,
    MissionBoard,
    MissionState,
)
from auto_pm.contracts.planning_workflow import (
    HumanProofReadiness,
    PlanningWorkflowItem,
    StartClaimReview,
)
from auto_pm.contracts.pm_cockpit import (
    CockpitUserAction,
    PmCockpitActivity,
    PmCockpitBoardCard,
    PmCockpitCheckpointEvidence,
    PmCockpitCompletion,
    PmCockpitCompletionState,
    PmCockpitEvidence,
    PmCockpitEvidenceCurrency,
    PmCockpitFocus,
    PmCockpitMissionBoard,
    PmCockpitPendingScopeCard,
    PmCockpitProjectCard,
    PmCockpitResume,
    PmCockpitResumeState,
    PmCockpitSnapshot,
    PmCockpitWorkNode,
)
from auto_pm.contracts.pm_facade import PlanningApprovalResult, PmConfirmationCard, PmRunOutcome
from auto_pm.contracts.workspace_context import WorkspaceProjectMapping, WorkspaceRegistry
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.control_root_guard import ControlRootGuardError
from auto_pm.infrastructure.personal_workspace import personal_state_root

log = logging.getLogger(__name__)

_TERMINAL_MISSION_STATES = frozenset({MissionState.CLOSED, MissionState.CANCELLED})
_CLOSE_PREPARE_KEY = "cockpit-close-prepare:"
_CLOSE_COMPLETE_KEY = "cockpit-close-complete:"
_COMPLETED_MESSAGE = "已完成：变更单与台账已同步。"
_PENDING_SYNC_MESSAGE = "台账同步未完成，已保留现场；可稍后重试。"
_CLOSE_NEXT_STEP = "验收记录已保存，不用重新验收；请关闭驾驶舱窗口，再由主执行重试收口。"
_NOT_READY_MESSAGE = (
    "收尾失败：必要证据或状态未就绪，这次没有写入。"
    "验收记录已保存；请关闭驾驶舱窗口，由主执行查明原因后重试收口。"
)
_LEDGER_BUSY_MESSAGE = "收尾失败：账本正被占用（只读或被锁），这次没有写入。" + _CLOSE_NEXT_STEP
_CLOSE_UNEXPECTED_MESSAGE = "收尾失败：读写账本时出错（详情已写入日志），这次没有写入。" + _CLOSE_NEXT_STEP
_LEDGER_BUSY_MARKERS = ("readonly", "read-only", "locked", "busy")
_SYNC_PENDING_NOTE = "验收已记录，变更单与台账尚未同步完成；完成前不会显示为已完成。"
_SYNC_COMPLETED_NOTE = "已验收并完成变更单与台账同步。"
_UNVERIFIABLE_REASON = "无法核验验收证据：读取失败，未做任何修复。"
_REASON_LIMIT = 200
_LEASE_ENVIRONMENT = "AUTO_PM_EXECUTION_LEASE_TOKEN"
_START_READY_REASON = "等待您确认开工；确认前不会创建或启动任何执行。"
_ALREADY_VERIFIED_MESSAGE = "该需求已执行并验证，等待验收；请直接确认验收，不要重复执行。"
_APPROVER_MISSING_REASON = "未配置批准人，不能批准；请先设置环境变量 AUTO_PM_COCKPIT_APPROVER。"
_ADMISSION_RELEASE_HINT = "。放行请在命令行用 pm approve --admission-release-ref。"


def _clip(text: str) -> str:
    """Bound a user-facing reason to the contract limit without altering short text."""
    return text if len(text) <= _REASON_LIMIT else text[: _REASON_LIMIT - 1] + "…"


class PmCockpitError(RuntimeError):
    """Raised only for a user-confirmed cockpit action that cannot proceed safely."""


@dataclass(frozen=True)
class _ProjectFacts:
    """Internal, immutable-reader facts used to build one presentation card."""

    missions: tuple[Mission, ...]
    works: tuple[WorkItem, ...]
    runs_by_work: dict[str, tuple[RunItem, ...]]
    checkpoints: tuple[CheckpointItem, ...]
    started_run_ids: frozenset[str]
    start_claim_reviews: dict[str, StartClaimReview]


_EXPECTED_CAPABILITIES = {"PARK": "SUPPORTED", "RESUME_PARKED": "SUPPORTED", "PREEMPT": "UNSUPPORTED"}
_CAPABILITY_DECLARED = (
    "已批准的手动工单可由负责人选为当前任务。搁着的任务支持按断点拿回（pm unpark）；运行中不自动插队。"
)
_BOARD_CLOSED_SHOWN = 5
_CAPABILITY_UNVERIFIED = "挂起与插队的能力查询未能确认；为安全起见这些操作保持停用，驾驶舱不会假装挂起。"


class PmCockpitService:
    """Project the registered workspace without creating indexes, caches, or databases."""

    _REGISTRY_RELATIVE_PATH = Path(
        "SYS-2026-001_WorkspaceGovernance", "workspace_registry.json"
    )

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        registry_path: str | Path | None = None,
        store: ContinuityStore | None = None,
        closure_service: PmClosureService | None = None,
        facade: PmFacadeService | None = None,
        approver: str = "",
        control_root: str | Path | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        # ``workspace_root`` is where the GUI was started (the execution root, possibly a linked candidate);
        # ``control_root`` is the governed main root that owns the registry, the store and every write.
        self._workspace_root = Path(workspace_root).resolve()
        self._control_root = Path(control_root).resolve() if control_root is not None else self._workspace_root
        selected = Path(registry_path) if registry_path is not None else self._REGISTRY_RELATIVE_PATH
        self._registry_path = (
            selected.resolve()
            if selected.is_absolute()
            else (self._control_root / selected).resolve()
        )
        self._store = store or ContinuityStore(self._control_root)
        self._displayed_ledger_lock = Lock()
        self._displayed_workspace_ledger: tuple[str, ...] | None = None
        self._closure_service = closure_service
        self._facade_override = facade
        self._approver = approver.strip()
        self._now = now or (lambda: datetime.now(UTC))

    def build_agent_handoff(self, project_id: str, *, cli_argv: Sequence[str]) -> dict[str, Any]:
        """Copy the binding of the existing cockpit store without reopening it under another profile."""
        from auto_pm.application.core.agent_onboard_service import AgentOnboardService

        with self._displayed_ledger_lock:
            displayed_ledger = self._displayed_workspace_ledger
        return AgentOnboardService(
            self._workspace_root, control_root=self._control_root,
        ).build_handoff(
            project_id, cli_argv=cli_argv, opened_store=self._store,
            displayed_workspace_ledger=displayed_ledger,
        )

    def _snapshot_ledger_evidence(self) -> tuple[Literal["workspace", "personal"], tuple[str, ...]] | None:
        try:
            return self._store.handoff_ledger_evidence()
        except (ContinuityStoreError, ControlRootGuardError, OSError):
            return None

    def _real_facade(self) -> PmFacadeService:
        """The facade of the governed control root; execution runs against the GUI's own root."""
        return PmFacadeService(self._control_root, execution_root=self._workspace_root)

    def snapshot(self, *, detailed_approval: bool = True) -> PmCockpitSnapshot:
        """Return the default screen's complete status without initializing any persistence."""
        notices: list[str] = []
        try:
            mappings = self._mappings(notices)
        except PmCockpitError as error:
            return PmCockpitSnapshot(projects=(), notices=(str(error),))

        store_note = self._store_note()
        capture_ledger = (
            self._displayed_workspace_ledger is None and not store_note and self._registry_path.is_file()
        )
        ledger_before = self._snapshot_ledger_evidence() if capture_ledger else None
        cards: list[PmCockpitProjectCard] = []
        activities: list[PmCockpitActivity] = []
        pending: list[PmCockpitPendingScopeCard] = []
        planning: list[PlanningWorkflowItem] = []
        boards: list[PmCockpitMissionBoard] = []
        if store_note:
            notices.append(store_note)
        proof = ApprovalProofService(self._control_root).cockpit_readiness(detailed=detailed_approval)
        if proof.reason:
            notices.append(proof.reason)
        for mapping in mappings:
            if store_note:
                cards.append(self._unavailable_card(mapping, store_note))
                continue
            try:
                facts = self._snapshot_facts(mapping.project_id)
                project_pending = self._pending_cards(mapping, facts, notices, proof)
                pending.extend(project_pending)
                cards.append(self._card(mapping, facts, proof, project_pending))
                activities.extend(self._activities(mapping.project_id, facts))
                try:
                    planning.extend(
                        item.with_readiness(proof) for item in self._store.list_planning_workflow(mapping.project_id)
                    )
                except (ContinuityStoreError, sqlite3.Error, OSError, ValueError):
                    notices.append(f"{mapping.project_id}: 规划进度无法安全读取。")
                boards.append(
                    self._board(
                        mapping,
                        self._store.list_missions_by_board(
                            mapping.project_id, closed_limit=_BOARD_CLOSED_SHOWN
                        ),
                        facts,
                        proof,
                    )
                )
            except (ContinuityStoreError, sqlite3.Error, OSError, ValueError) as error:
                note = "连续性记录无法安全读取；驾驶舱没有尝试修复或重建它。"
                notices.append(f"{mapping.project_id}: {note}")
                cards.append(self._unavailable_card(mapping, note, error))
        if capture_ledger and boards and (ledger_before is None or ledger_before[0] == "workspace"):
            ledger_after = self._snapshot_ledger_evidence()
            with self._displayed_ledger_lock:
                if self._displayed_workspace_ledger is None:
                    # A refresh must not replace the identity of the ledger first shown in this window.
                    # An empty tuple also blocks copies when the displayed identity could not be verified.
                    self._displayed_workspace_ledger = (
                        ledger_before[1] if ledger_before and ledger_before == ledger_after
                        and ledger_before[1][-1] != "absent" else ()
                    )
        notices.append(self._capability_notice())
        return PmCockpitSnapshot(
            projects=tuple(cards),
            activities=tuple(activities),
            pending_cards=tuple(pending),
            planning_workflow=tuple(planning),
            boards=tuple(boards),
            notices=tuple(dict.fromkeys(notices)),
        )

    @staticmethod
    def _authoritative_run(runs: tuple[RunItem, ...]) -> RunItem | None:
        """Select the authoritative run preserving ``list_runs`` newest-first ordering.

        Non-terminal runs take precedence over terminal runs (so a failed run replaced by an
        active run never shadows the replacement even on equal timestamps); among terminal runs,
        the newest non-cancelled run wins.
        """
        terminal = {RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED}
        return (
            next((item for item in runs if item.state not in terminal), None)
            or next((item for item in runs if item.state is not RunState.CANCELLED), None)
            or (runs[0] if runs else None)
        )

    @staticmethod
    def _canonical_run_owner(run: RunItem) -> str:
        """Preserve canonical ``adapter:owner`` identity without double-prefixing."""
        executor = run.executor_id.strip()
        if not executor:
            return ""
        if ":" in executor or not run.adapter:
            return executor
        return f"{run.adapter}:{executor}"

    def _project_workstation(
        self,
        mission: Mission,
        facts: _ProjectFacts,
        *,
        currency: PmCockpitEvidenceCurrency | None = None,
    ) -> tuple[str, str, str, str, str]:
        """Authoritatively project workstation visibility from persisted Run + ExecutionIntent.

        Never infers project or workstation ownership from branch names, and never borrows
        another mission's Work via project-level fallback.
        """
        providers = mission.authority.routing.allowed_providers
        work_id = (mission.root_work_id or "").strip()
        if not work_id:
            runs: tuple[RunItem, ...] = ()
        elif work_id in facts.runs_by_work:
            runs = facts.runs_by_work[work_id]
        elif self._store.db_path.is_file():
            runs = self._store.list_runs(work_id, include_terminal=True)
        else:
            runs = ()

        latest_run = self._authoritative_run(runs)
        raw_intent = (
            self._store.get_execution_intent("desk:" + mission.mission_id)
            if self._store.db_path.is_file()
            else None
        )
        # Only pair ExecutionIntent with latest_run when it describes that same run (or before run creation).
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

        # Only publish Run ID, path, and branch once a persisted Run exists; an unmaterialized
        # ExecutionIntent reservation without a Run is an incomplete claim, not an opened workstation.
        run_id = latest_run.run_id if latest_run is not None else ""
        workstation_path = latest_run.worktree_path if latest_run is not None else ""
        workstation_branch = (
            intent.receipt.branch_name if (latest_run is not None and intent is not None) else ""
        )
        workstation_owner = (
            intent.receipt.owner_id
            if intent is not None
            else (self._canonical_run_owner(latest_run) if latest_run is not None else "")
        )

        if mission.state in (MissionState.ACCEPTED, MissionState.CLOSED):
            ws_status = "已人工签收"
        elif mission.state is MissionState.ACCEPTANCE_PENDING:
            # Evaluate QC evidence currency independently of human-signing readiness:
            # a signing-policy outage blocks signing, not the workstation's passed QC checkpoint.
            if currency is None:
                currency, _ = self._evidence_currency(mission)
            if currency is PmCockpitEvidenceCurrency.CURRENT:
                ws_status = "品控已通过，待人工签收"
            else:
                ws_status = "已交件，待品控复核"
        elif mission.state is MissionState.ACTIVE:
            if latest_run is not None and latest_run.state in (RunState.FAILED, RunState.BLOCKED):
                ws_status = "已交件，独立品控阻塞"
            elif latest_run is not None and latest_run.state is RunState.VERIFYING:
                ws_status = "已交件，独立品控未通过／待复核"
            elif latest_run is not None:
                ws_status = "工位已开"
            elif intent is not None:
                ws_status = "领单未完成，请沿原单重试领取"
            elif providers:
                ws_status = project_claim_role(self._control_root, mission.subject_project_id)[1] or "待领单"
            else:
                ws_status = "待启动工位"
        elif mission.state is MissionState.AWAITING_APPROVAL and providers:
            ws_status = "待领单"
            if not runs and raw_intent is None:
                ws_status = project_claim_role(self._control_root, mission.subject_project_id)[1] or ws_status
        elif mission.state is MissionState.BLOCKED:
            ws_status = "工位阻塞，待决策"
        elif mission.state is MissionState.PARKED:
            ws_status = "工位已搁置"
        else:
            ws_status = ""

        if mission.state in {MissionState.ACTIVE, MissionState.PARKED}:
            _, issue = PmFacadeService(self._control_root, store=self._store).handoff_evidence(mission, latest_run)
            if issue:
                return issue, run_id, "", "", workstation_owner
        return ws_status, run_id, workstation_path, workstation_branch, workstation_owner

    def _board(
        self,
        mapping: WorkspaceProjectMapping,
        board: MissionBoard,
        facts: _ProjectFacts,
        proof: HumanProofReadiness,
    ) -> PmCockpitMissionBoard:
        """The four columns, read-only (TD-071 card 4): who is in hand, who waits for you, who is put down and why."""

        now = self._now()

        focus_problem = ""
        if any(m.authority.routing.allowed_providers and m.state is MissionState.AWAITING_APPROVAL for m in board.waiting):
            if self._capability_notice() != _CAPABILITY_DECLARED:
                focus_problem = _CAPABILITY_UNVERIFIED
            else:
                try:
                    ApprovalProofService(self._control_root).committed_studio_owner()
                except ApprovalProofError as error:
                    focus_problem = str(error)

        def plain(mission: Mission) -> PmCockpitBoardCard:
            providers = mission.authority.routing.allowed_providers
            label = self._milestone(mission)
            note = ""
            can_focus = False
            acceptance_pending = False
            can_accept = False
            acceptance_pin_required = False
            currency: PmCockpitEvidenceCurrency | None = None
            if providers and mission.state is MissionState.AWAITING_APPROVAL:
                label = "已批准，待选择当前任务"
                problem = focus_problem
                if not mission.authority.valid_from <= now < mission.authority.expires_at:
                    problem = "任务授权不在有效期内，请先核对授权。"
                if len(board.active) > 1:
                    problem = "当前有多个在办任务，请先核对工作室记录。"
                can_focus = not problem
                note = problem or "授权主办：" + "、".join(providers)
            elif providers and mission.state is MissionState.ACTIVE:
                label = "当前任务"
                note = "授权主办：" + "、".join(providers)
            elif mission.state is MissionState.ACCEPTANCE_PENDING:
                acceptance_pending = True
                work = self._primary_work(mission, facts.works)
                if self._is_blocked(mission, work, facts.runs_by_work):
                    note = "存在需要您决策的阻塞事项，暂不可直接验收。"
                elif proof.status == "BLOCKED":
                    label = "终验签署暂不可用，待环境维护者处理"
                    note = proof.reason
                else:
                    currency, reason = self._evidence_currency(mission)
                    if currency is not PmCockpitEvidenceCurrency.CURRENT:
                        note = reason
                    else:
                        can_accept = True
                        acceptance_pin_required = proof.status == "PIN_REQUIRED"
                        note = "本人输入口令，确认最终验收" if acceptance_pin_required else "确认最终验收"
            ws_status, run_id, ws_path, ws_branch, ws_owner = self._project_workstation(
                mission, facts, currency=currency
            )
            return PmCockpitBoardCard(
                mission_id=mission.mission_id,
                version=mission.version,
                title=mission.title,
                state_label=label,
                note=note,
                can_focus=can_focus,
                acceptance_pending=acceptance_pending,
                can_accept=can_accept,
                acceptance_pin_required=acceptance_pin_required,
                workstation_status=ws_status,
                run_id=run_id,
                workstation_path=ws_path,
                workstation_branch=ws_branch,
                workstation_owner=ws_owner,
            )

        parked = []
        for item in board.parked:
            days = (now - item.park.parked_at).total_seconds() / 86_400
            stale = days > PARKED_STALE_DAYS
            note = (
                f"为什么放下：{item.park.reason}；断点：{item.checkpoint_summary}；"
                f"放下于 {ContinuityStore.local_time_text(item.park.parked_at.isoformat())}"
            )
            if stale:
                note += f"；已搁着超过 {PARKED_STALE_DAYS} 天，请决定拿回还是作废"
            ws_status, run_id, ws_path, ws_branch, ws_owner = self._project_workstation(
                item.mission, facts
            )
            parked.append(
                PmCockpitBoardCard(
                    mission_id=item.mission.mission_id,
                    title=item.mission.title,
                    state_label=self._milestone(item.mission),
                    note=note,
                    stale=stale,
                    workstation_status=ws_status,
                    run_id=run_id,
                    workstation_path=ws_path,
                    workstation_branch=ws_branch,
                    workstation_owner=ws_owner,
                )
            )
        shown_closed = board.closed[:_BOARD_CLOSED_SHOWN]
        return PmCockpitMissionBoard(
            project_id=mapping.project_id,
            project_name=self._project_name(mapping),
            open_count=board.open_count,
            desk_providers={
                m.mission_id: m.authority.routing.allowed_providers
                for m in (*board.active, *board.waiting, *(row.mission for row in board.parked))
                if m.authority.routing.allowed_providers
            },
            open_limit=OPEN_MISSION_SOFT_LIMIT,
            active=tuple(plain(mission) for mission in board.active),
            waiting=tuple(plain(mission) for mission in board.waiting),
            parked=tuple(parked),
            closed=tuple(plain(mission) for mission in shown_closed),
            closed_hidden=len(board.closed) - len(shown_closed) + board.closed_hidden,
        )

    def focus_manual_ticket(
        self, project_id: str, mission_id: str, version: int, active_id: str, active_version: int,
        summary: str, pin: str,
    ) -> str:
        """Bind the operator's choice to both cards they actually saw; the action creates no Run."""
        self._mapping(project_id)
        switcher = MissionSwitchService(self._control_root, store=self._store, now=self._now)
        try:
            board = switcher.board(project_id)
            target = next((m for m in board.waiting if m.mission_id == mission_id), None)
            if target is None or target.state is not MissionState.AWAITING_APPROVAL or not target.authority.routing.allowed_providers:
                raise PmCockpitError("所选工单不再等待负责人切换，请刷新。")
            if not target.authority.valid_from <= self._now() < target.authority.expires_at:
                raise PmCockpitError("任务授权不在有效期内，请先核对授权。")
            if len(board.active) > 1:
                raise PmCockpitError("当前有多个在办任务，请先核对工作室记录。")
            if self._capability_notice() != _CAPABILITY_DECLARED:
                raise PmCockpitError(_CAPABILITY_UNVERIFIED)
            if active_id and not summary.strip():
                raise PmCockpitError("请记录当前任务的断点，方便回来接着做。")
            outcome = switcher.switch(
                project_id=project_id, to_mission_id=mission_id,
                reason=f"负责人选择工单 {mission_id}", summary=summary, as_owner="",
                approval_evidence_ref="", approval_pin=pin, expected_target_version=version,
                expected_active=(active_id, active_version),
            )
        except MissionSwitchError as error:
            raise PmCockpitError(str(error)) from error
        return outcome.note

    @staticmethod
    def _capability_notice() -> str:
        """Say what the shared query declares about parking and pre-emption; anything unexpected keeps them off."""
        try:
            capabilities = validate_runtime_capabilities(ContinuityQueryService.capabilities())
        except Exception:  # 共用生产者抛什么都按“未能确认”处理（卡 060：抛错时快照不崩、操作保持停用）
            log.warning("能力声明读取失败，按未能确认处理", exc_info=True)
            return _CAPABILITY_UNVERIFIED
        declared = {item.action.value: item.status for item in capabilities.actions}
        if (
            capabilities.parking_supported is not True
            or capabilities.preemption_supported
            or declared != _EXPECTED_CAPABILITIES
        ):
            return _CAPABILITY_UNVERIFIED
        return _CAPABILITY_DECLARED

    def evidence(self, project_id: str) -> PmCockpitEvidence:
        """Return bounded provenance for the evidence drawer, never execution credentials."""
        mapping = self._mapping(project_id)
        store_note = self._store_note()
        if store_note:
            return self._empty_evidence(mapping.project_id, store_note)
        try:
            facts = self._facts(mapping.project_id)
        except (ContinuityStoreError, sqlite3.Error, OSError, ValueError):
            return self._empty_evidence(
                mapping.project_id,
                "连续性记录无法安全读取；未执行修复、迁移或重建。",
            )

        mission = self._primary_mission(facts.missions)
        work = self._primary_work(mission, facts.works)
        run = (
            self._primary_run(facts.runs_by_work.get(work.work_id, ()))
            if mission and work
            else None
        )
        focus = PmCockpitFocus(
            mission_id=mission.mission_id if mission else "",
            work_id=work.work_id if mission and work else "",
            run_id=run.run_id if run else "",
            run_state=self._state_label(run.state.value) if run else "",
        )
        currency, currency_reason = self._evidence_currency(mission)
        resume = self._resume(mission, work, run, facts, currency, currency_reason)
        graph = tuple(
            PmCockpitWorkNode(
                work_id=work.work_id,
                title=work.title,
                state=self._state_label(work.state.value),
                owner=work.owner,
                runs=tuple(
                    f"{run.run_id} · {self._state_label(run.state.value)}"
                    for run in facts.runs_by_work.get(work.work_id, ())
                ),
            )
            for work in facts.works
        )
        checkpoints = tuple(
            PmCockpitCheckpointEvidence(
                checkpoint_id=item.checkpoint_id,
                summary=item.summary,
                evidence=item.evidence,
                created_at=item.created_at,
                run_id=item.run_id,
                is_current_run=bool(focus.run_id) and item.run_id == focus.run_id,
            )
            for item in facts.checkpoints
        )
        verification = tuple(
            evidence
            for checkpoint in checkpoints
            for evidence in checkpoint.evidence
        )
        return PmCockpitEvidence(
            project_id=mapping.project_id,
            decision_id=mission.authority.decision_id if mission else "",
            change_id=mission.authority.change_id if mission else "",
            read_set=self._read_set(),
            work_graph=graph,
            checkpoints=checkpoints,
            verification_evidence=verification,
            status_note="证据来自不可变只读连续性记录；未读取或展示执行租约。",
            focus=focus,
            evidence_currency=currency,
            evidence_currency_reason=currency_reason,
            resume=resume,
        )

    def confirm_start(self, mission_id: str) -> PmConfirmationCard:
        """Apply the first human confirmation without exposing root Work identifiers."""
        try:
            return self._real_facade().confirm_start(mission_id)
        except PmFacadeError as error:
            raise PmCockpitError(str(error)) from error

    def start_execution(self, mission_id: str) -> PmRunOutcome:
        """Run one approved Mission in isolation and verify it; keep this off the UI thread."""

        mission_id = mission_id.strip()
        if not mission_id:
            raise PmCockpitError("未找到可启动的需求。")
        try:
            mission = self._store.get_mission(mission_id)
        except (ContinuityStoreError, sqlite3.Error, OSError, ValueError) as error:
            raise PmCockpitError("无法读取该需求，已保留现场。") from error
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            raise PmCockpitError(_ALREADY_VERIFIED_MESSAGE)
        if mission.state not in {
            MissionState.DRAFT,
            MissionState.AWAITING_APPROVAL,
            MissionState.ACTIVE,
        }:
            raise PmCockpitError("该需求当前不能开始执行。")
        facade = self._facade_override or self._real_facade()
        try:
            card = facade.recover_planning_scope_card(mission_id)
            return facade.run_approved_planning(
                    card,
                    expected_plan_hash=card.plan_hash,
                    lease_token=secrets.token_urlsafe(32),
                    lease_token_environment=_LEASE_ENVIRONMENT,
                )
        except PmFacadeError as error:
            raise PmCockpitError(str(error)) from error

    def approve_scope(self, request_id: str, plan_hash: str, *, approval_pin: str = '') -> PlanningApprovalResult:
        """Apply the user's one scope approval; the approver comes from configuration only."""

        request_id, plan_hash = request_id.strip(), plan_hash.strip()
        if not request_id or not plan_hash:
            raise PmCockpitError("未找到要批准的范围卡。")
        if not self._approver and (
            not approval_pin
            or ApprovalProofService(self._control_root).cockpit_readiness(detailed=False).status != "PIN_REQUIRED"
        ):
            raise PmCockpitError(_APPROVER_MISSING_REASON)
        facade = self._facade_override or self._real_facade()
        try:
            return facade.approve_pending_planning_scope_card(
                    request_id,
                    expected_plan_hash=plan_hash,
                    approver=self._approver,
                    approval_evidence_ref=self._approval_evidence(plan_hash),
                    **({'approval_pin': approval_pin} if approval_pin else {}),
                )
        except PmFacadeError as error:
            raise PmCockpitError(str(error)) from error

    def approve_scope_with_focus(
        self,
        request_id: str,
        plan_hash: str,
        *,
        approval_pin: str = "",
        focus_if_empty: bool = False,
    ) -> tuple[PlanningApprovalResult, bool, str]:
        """Approve one scope and, when requested on an empty active board, also focus the manual ticket using the same PIN.

        Creates no Run, worktree, or lease; never pre-empts an existing active mission.
        """
        result = self.approve_scope(request_id, plan_hash, approval_pin=approval_pin)
        if not focus_if_empty or not approval_pin:
            return result, False, ""
        try:
            mission = self._store.get_mission(result.mission_id)
            if (
                mission.state is not MissionState.AWAITING_APPROVAL
                or not mission.authority.routing.allowed_providers
                or not mission.authority.valid_from <= self._now() < mission.authority.expires_at
            ):
                return result, False, ""
            if self._capability_notice() != _CAPABILITY_DECLARED:
                return result, False, _CAPABILITY_UNVERIFIED
            switcher = MissionSwitchService(self._control_root, store=self._store, now=self._now)
            board = switcher.board(mission.subject_project_id)
            if board.active:
                return result, False, ""
            switcher.switch(
                project_id=mission.subject_project_id,
                to_mission_id=mission.mission_id,
                reason=f"空看板批准范围并选定当前任务 {mission.mission_id}",
                summary="",
                as_owner="",
                approval_evidence_ref="",
                approval_pin=approval_pin,
                expected_target_version=mission.version,
                expected_active=("", 0),
            )
        except Exception as error:
            # Approval already returned. A read or switch failure cannot tell us whether focus changed.
            log.warning("Scope approved, focus unconfirmed (%s)", type(error).__name__)
            return result, False, "选定状态请刷新核对，无需重复批准。"
        return result, True, ""

    def _approval_evidence(self, plan_hash: str) -> str:
        """Deterministic, secret-free reference to this cockpit click, so a retry is idempotent."""

        who = hashlib.sha256(self._approver.encode("utf-8")).hexdigest()[:8]
        return f"user-confirmation:cockpit-{plan_hash[:16]}-{who}"

    def confirm_acceptance(self, mission_id: str, *, approval_pin: str = '') -> PmConfirmationCard:
        """Apply final user acceptance after the existing verification gate has opened."""
        try:
            return self._real_facade().accept(mission_id, **({'approval_pin': approval_pin} if approval_pin else {}))
        except PmFacadeError as error:
            raise PmCockpitError(str(error)) from error

    def close_accepted(self, mission_id: str) -> PmCockpitCompletion:
        """Close one accepted Mission through the closure service; callers must keep this
        off the UI thread.  Only a COMPLETED closure receipt yields COMPLETED."""
        return self.close_accepted_with_reason(mission_id)[0]

    def close_accepted_with_reason(self, mission_id: str) -> tuple[PmCockpitCompletion, str]:
        """The very closure ``close_accepted`` runs, plus the refusal or pending reason
        (empty when completed) that the cockpit keeps out of its fixed sentences.
        ``pm close`` prints it so an IDE agent can tell the user what to fix."""
        mission_id = mission_id.strip()
        if not mission_id:
            raise PmCockpitError("未找到可收尾的需求。")
        try:
            mission = self._store.get_mission(mission_id)
        except (ContinuityStoreError, sqlite3.Error, OSError, ValueError) as error:
            if ledger_busy(error):
                raise PmCockpitError(_LEDGER_BUSY_MESSAGE) from error
            raise PmCockpitError("无法读取该需求，已保留现场。") from error
        if mission.state is MissionState.CLOSED:
            try:
                closed_by_closure = self._store.has_completed_closure(mission_id)
            except (ContinuityStoreError, sqlite3.Error, OSError) as error:
                raise PmCockpitError("无法读取该需求的收口记录，已保留现场。") from error
            if not closed_by_closure:
                raise PmCockpitError(
                    "该需求已关闭，但没有经过收口（没有收口记录）：验收过的文件可能没有并回控制根，请向 PM 说明。"
                )
            return PmCockpitCompletion(
                mission_id=mission_id,
                state=PmCockpitCompletionState.COMPLETED,
                message=_COMPLETED_MESSAGE,
            ), ""
        if mission.state is not MissionState.ACCEPTED:
            raise PmCockpitError("该需求尚未验收，不能收尾。")
        closure = self._closure_service or PmClosureService(
            self._control_root, store=self._store
        )
        try:
            preparation = closure.prepare_closure(
                mission_id, idempotency_key=_CLOSE_PREPARE_KEY + mission_id
            )
            receipt = closure.complete_closure(
                preparation.closure.closure_id,
                idempotency_key=_CLOSE_COMPLETE_KEY + mission_id,
            )
        except PmClosureError as error:
            log.exception("Cockpit closure refused: %s", mission_id)
            return PmCockpitCompletion(
                mission_id=mission_id,
                state=PmCockpitCompletionState.PENDING_SYNC,
                message=_LEDGER_BUSY_MESSAGE if ledger_busy(error) else _NOT_READY_MESSAGE,
            ), str(error)
        except (ContinuityStoreError, sqlite3.Error, OSError) as error:
            # A raw store failure (e.g. Windows handed the closure a read-only ledger) must
            # reach the user as a failure with a next step, never as silence.
            log.exception("Cockpit closure failed: %s", mission_id)
            return PmCockpitCompletion(
                mission_id=mission_id,
                state=PmCockpitCompletionState.PENDING_SYNC,
                message=closure_failure_message(error),
            ), str(error)
        if receipt.state is ClosureCompletionState.COMPLETED:
            return PmCockpitCompletion(
                mission_id=mission_id,
                state=PmCockpitCompletionState.COMPLETED,
                message=_COMPLETED_MESSAGE,
            ), ""
        log.warning("Cockpit closure pending sync: %s", mission_id)
        return PmCockpitCompletion(
            mission_id=mission_id,
            state=PmCockpitCompletionState.PENDING_SYNC,
            message=_PENDING_SYNC_MESSAGE,
        ), receipt.pending_reason or ""

    def _mappings(self, notices: list[str] | None = None) -> tuple[WorkspaceProjectMapping, ...]:
        self._require_workspace_path(self._registry_path)
        if not self._registry_path.is_file():
            if self._registry_path == self._control_root / self._REGISTRY_RELATIVE_PATH:
                try:
                    local = personal_project_mapping(self._control_root)
                    if local is not None:
                        slot = personal_state_root(self._control_root)
                        if slot is None:
                            raise PmCockpitError("个人工作空间登记已改变。")
                        return (local, *local_children(self._control_root, slot, notices))
                except (OSError, ValueError, RuntimeError) as error:
                    raise PmCockpitError(str(error)) from error
            raise PmCockpitError("工作空间项目清单不存在，驾驶舱已保持只读并停止加载。")
        try:
            registry = WorkspaceRegistry.model_validate_json(
                self._registry_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as error:
            raise PmCockpitError("工作空间项目清单格式无效，驾驶舱没有猜测项目归属。") from error
        return registry.projects

    def _mapping(self, project_id: str) -> WorkspaceProjectMapping:
        notices: list[str] = []
        for mapping in self._mappings(notices):
            if mapping.project_id == project_id:
                return mapping
        reason = next((notice for notice in notices if notice.startswith(f"本地工程 {project_id}：")), "")
        raise PmCockpitError(reason or "该项目不在工作空间项目清单中，无法显示未经登记的状态。")

    def _store_note(self) -> str:
        if not self._store.ledger_exists():
            return "尚未建立连续性记录；驾驶舱仅显示项目清单，未创建任何数据。"
        return ""

    def _facts(self, project_id: str) -> _ProjectFacts:
        """The whole history of one project, for the evidence view the user opens on that project."""

        missions = self._store.list_missions(project_id, include_terminal=True)
        works = self._store.list_works(project_id, include_terminal=True)
        runs_by_work = {
            work.work_id: self._store.list_runs(work.work_id, include_terminal=True)
            for work in works
        }
        return self._facts_from(missions, works, runs_by_work)

    def _snapshot_facts(self, project_id: str) -> _ProjectFacts:
        """What the default screen needs of one project, without reading its whole history (audit 78, 5).

        Every open card and the latest closed one (the card shown when none is open), every unfinished Work plus the
        shown card's root Work, and the Runs of only the Work the card shows.  The project card, the activity feed and
        the pending cards built from these are the same as from the full history; the snapshot refreshes every project,
        so its cost no longer grows with every card, Work and Run ever finished.
        """

        missions = self._store.list_missions(project_id, include_terminal=True, terminal_limit=1)
        works = self._store.list_works(project_id, include_terminal=True, terminal_limit=0)
        mission = self._primary_mission(missions)
        root_id = mission.root_work_id if mission else None
        if root_id and all(work.work_id != root_id for work in works):
            try:
                works = (self._store.get_work(root_id), *works)
            except ContinuityStoreError:
                pass  # the full history would not find it either; the card falls back to an unfinished Work
        work = self._primary_work(mission, works)
        shown = {work_id for work_id in (work.work_id if work else None, root_id) if work_id}
        runs_by_work = {
            work_id: self._store.list_runs(work_id, include_terminal=True) for work_id in sorted(shown)
        }
        return self._facts_from(missions, works, runs_by_work)

    def _facts_from(
        self,
        missions: tuple[Mission, ...],
        works: tuple[WorkItem, ...],
        runs_by_work: dict[str, tuple[RunItem, ...]],
    ) -> _ProjectFacts:
        checkpoints = tuple(
            checkpoint
            for runs in runs_by_work.values()
            for run in runs
            if (checkpoint := self._store.latest_checkpoint(run.run_id)) is not None
        )
        started_run_ids: set[str] = set()
        start_claim_reviews: dict[str, StartClaimReview] = {}
        for runs in runs_by_work.values():
            for run in runs:
                if run.state is RunState.READY:
                    review = unconfirmed_start_claim(self._store.list_run_activities(run.run_id))
                    if review is not None:
                        start_claim_reviews[run.run_id] = review
                try:
                    self._store.get_run_started_evidence(run.run_id)
                except ContinuityStoreError:
                    continue
                started_run_ids.add(run.run_id)
        return _ProjectFacts(
            missions=missions,
            works=works,
            runs_by_work=runs_by_work,
            checkpoints=checkpoints,
            started_run_ids=frozenset(started_run_ids),
            start_claim_reviews=start_claim_reviews,
        )

    def _card(
        self, mapping: WorkspaceProjectMapping, facts: _ProjectFacts, proof: HumanProofReadiness,
        pending: tuple[PmCockpitPendingScopeCard, ...],
    ) -> PmCockpitProjectCard:
        mission = self._primary_mission(facts.missions)
        if mission is None and pending:
            blocked = not any(card.can_approve for card in pending)
            return PmCockpitProjectCard(
                project_id=mapping.project_id,
                project_name=self._project_name(mapping),
                mission=pending[0].objective if len(pending) == 1 else f"已提交 {len(pending)} 份范围",
                milestone="范围审查",
                progress="范围已保存",
                blocked=blocked,
                verification=next((item.claim_notice for item in pending if item.claim_notice), "等待范围确认后执行"),
                risk="待核验审批条件" if blocked else "待审阅范围",
                current_owner="环境维护者" if proof.status == "BLOCKED" else "审批人",
                next_user_action=pending[0].approve_blocked_reason if blocked else "请在范围卡审阅并确认",
                needs_policy_repair=proof.status == "BLOCKED",
            )

        work = self._primary_work(mission, facts.works)
        blocked = self._is_blocked(mission, work, facts.runs_by_work)
        action, next_action = self._next_action(mission, blocked)
        focused_run = self._primary_run(facts.runs_by_work.get(work.work_id, ())) if work else None
        claim_review = facts.start_claim_reviews.get(focused_run.run_id) if focused_run else None
        review_start = mission is not None and mission.state is MissionState.ACTIVE and claim_review is not None
        if review_start and not blocked and claim_review is not None:
            action, next_action = CockpitUserAction.REVIEW_ESCALATION, claim_review.reason
            blocked = True
        acceptance_pin_required = False
        repair_acceptance = action is CockpitUserAction.CONFIRM_ACCEPTANCE and proof.status == "BLOCKED"
        if action is CockpitUserAction.CONFIRM_ACCEPTANCE:
            if proof.status == "BLOCKED":
                action, next_action = CockpitUserAction.NONE, proof.reason
                blocked = True
            else:
                currency, reason = self._evidence_currency(mission)
                if currency is not PmCockpitEvidenceCurrency.CURRENT:
                    action, next_action = CockpitUserAction.REVIEW_ESCALATION, reason
                    blocked = True
                elif proof.status == "PIN_REQUIRED":
                    acceptance_pin_required = True
                    next_action = "本人输入口令，确认最终验收"
        if repair_acceptance:
            milestone, progress = "最终验收", "终验签署暂不可用"
            verification = "验证记录已保存"
            risk, owner = "审批条件待维护者核实", "环境维护者"
        else:
            milestone = self._milestone(mission)
            progress = "启动待核对" if review_start else self._progress(
                mission, work, facts.runs_by_work, facts.started_run_ids
            )
            verification = self._verification(mission, work, facts.runs_by_work)
            risk = self._risk(mission, blocked)
            owner = work.owner if work else "驾驶舱待命"
        if mission and mission.authority.routing.allowed_providers:
            if mission.state is MissionState.AWAITING_APPROVAL:
                milestone, progress = "任务选择", "已批准，待选择"
            elif mission.state is MissionState.ACTIVE and focused_run is None:
                milestone, progress = "等待领取", "已选为当前任务"
                owner = "、".join(mission.authority.routing.allowed_providers)
                next_action = f"等待 {owner} 领取"
            issue = self._first_claim_issue(mission, focused_run, facts)
            if issue:
                milestone, verification, next_action = "领单条件待核对", issue, issue
                risk, owner = "执行技术栈待核对", "负责人"
        completion_state, completion_note = self._completion(mission)
        return PmCockpitProjectCard(
            project_id=mapping.project_id,
            project_name=self._project_name(mapping),
            mission=mission.title if mission else "暂无进行中的需求",
            mission_id=mission.mission_id if mission else "",
            milestone=milestone,
            progress=progress,
            blocked=blocked,
            verification=verification,
            risk=risk,
            current_owner=owner,
            next_user_action=next_action,
            user_action=action,
            acceptance_pin_required=acceptance_pin_required,
            needs_policy_repair=repair_acceptance,
            completion_state=completion_state,
            completion_note=completion_note,
        )

    @staticmethod
    def _completion(mission: Mission | None) -> tuple[PmCockpitCompletionState, str]:
        """Completion is a pure function of the Mission state: only CLOSED is complete."""
        if mission is not None and mission.state is MissionState.CLOSED:
            return PmCockpitCompletionState.COMPLETED, _SYNC_COMPLETED_NOTE
        if mission is not None and mission.state is MissionState.ACCEPTED:
            return PmCockpitCompletionState.PENDING_SYNC, _SYNC_PENDING_NOTE
        return PmCockpitCompletionState.NOT_STARTED, ""

    def _pending_cards(
        self,
        mapping: WorkspaceProjectMapping,
        facts: _ProjectFacts,
        notices: list[str],
        proof: HumanProofReadiness,
    ) -> tuple[PmCockpitPendingScopeCard, ...]:
        """Pending scope cards of one project; an unreadable record never hides the project card."""

        try:
            submitted = self._store.list_pending_planning_scope_cards(mapping.project_id)
        except (ContinuityStoreError, sqlite3.Error, OSError, ValueError):
            notices.append(
                f"{mapping.project_id}: 待批准范围卡无法安全读取；驾驶舱没有尝试修复或重建它。"
            )
            return ()

        def blocked_reason(scope_paths: tuple[str, ...], existing_mission_id: str) -> str:
            if proof.status == "BLOCKED":
                return proof.reason
            if not self._approver and proof.status != "PIN_REQUIRED":
                return _APPROVER_MISSING_REASON
            # TD-071 card 3: past the soft limit or over an open card's paths, the button stays off and
            # the reason says why; the user's word is given on the command line (pm approve --admission-release-ref).
            if existing_mission_id:
                # Continuing this already-admitted Mission never competes with its own scope.
                return ""
            verdict = admission_verdict(facts.missions, scope_paths)
            return _clip(verdict.reason() + _ADMISSION_RELEASE_HINT) if verdict.needs_user_release else ""

        claim_notice = ""
        if any(item.card.execution_grant.allowed_providers for item in submitted):
            _, claim_notice = project_claim_role(self._control_root, mapping.project_id)
        return tuple(
            PmCockpitPendingScopeCard(
                claim_notice=claim_notice if item.card.execution_grant.allowed_providers else "",
                approval_stage=item.approval_stage,
                project_id=mapping.project_id,
                project_name=self._project_name(mapping),
                request_id=item.card.request_id,
                plan_hash=item.card.plan_hash,
                spec_content_sha256=item.card.spec_content_sha256,
                revision=item.revision,
                objective=item.objective,
                acceptance_criteria=item.card.acceptance_criteria,
                scope_paths=item.card.scope_paths,
                risks=item.card.risks,
                non_goals=item.card.non_goals,
                executor=(
                    "、".join(item.card.execution_grant.allowed_providers)
                    if item.card.execution_grant.allowed_providers else f"{item.card.execution_grant.adapter.value} · "
                    f"{item.card.execution_grant.approved_model}"
                ),
                allowed_providers=item.card.execution_grant.allowed_providers,
                prerequisite_work_ids=item.card.execution_grant.prerequisite_work_ids,
                submitted_by=item.submitted_by,
                submitted_at=item.submitted_at,
                approver=self._approver,
                can_approve=not blocked_reason(item.card.scope_paths, item.existing_mission_id),
                approval_pin_required=proof.status == "PIN_REQUIRED",
                needs_policy_repair=proof.status == "BLOCKED",
                approve_blocked_reason=blocked_reason(item.card.scope_paths, item.existing_mission_id),
            )
            for item in submitted
        )

    def _unavailable_card(
        self,
        mapping: WorkspaceProjectMapping,
        note: str,
        error: Exception | None = None,
    ) -> PmCockpitProjectCard:
        detail = "无法读取" if error is not None else "尚未建立"
        return PmCockpitProjectCard(
            project_id=mapping.project_id,
            project_name=self._project_name(mapping),
            mission="暂无可核验的需求记录",
            milestone="等待连续性记录",
            progress="未启动",
            blocked=False,
            verification=f"{detail}验证记录",
            risk="中：需要先恢复可验证的治理记录",
            current_owner="驾驶舱待命",
            next_user_action="向 PM 描述需求；系统不会自动修复记录",
            user_action=CockpitUserAction.NONE,
        )

    def _activities(
        self,
        project_id: str,
        facts: _ProjectFacts,
    ) -> tuple[PmCockpitActivity, ...]:
        mission = self._primary_mission(facts.missions)
        if mission is None or not mission.root_work_id:
            return ()
        runs = facts.runs_by_work.get(mission.root_work_id, ())
        run = self._primary_run(runs)
        if run is None:
            return ()
        return tuple(
            self._activity(project_id, mission, mission.root_work_id, activity)
            for activity in self._store.list_run_activities(run.run_id)
        )

    @staticmethod
    def _primary_run(runs: tuple[RunItem, ...]) -> RunItem | None:
        terminal = {RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED}
        return next((run for run in runs if run.state not in terminal), None) or (
            runs[0] if runs else None
        )

    @staticmethod
    def _activity(
        project_id: str,
        mission: Mission,
        work_id: str,
        activity: ExecutionActivity,
    ) -> PmCockpitActivity:
        titles = {
            ExecutionActivityStage.READY: "执行已授权",
            ExecutionActivityStage.STARTING: "正在启动",
            ExecutionActivityStage.RUNNING: "执行进程已启动",
            ExecutionActivityStage.PROJECTED: "执行结果已投影",
            ExecutionActivityStage.VERIFYING: "正在验证",
            ExecutionActivityStage.CHECKPOINTED: "验证证据已保存",
            ExecutionActivityStage.BLOCKED: "执行被阻塞",
            ExecutionActivityStage.PENDING: "执行状态待核验",
            ExecutionActivityStage.SUCCEEDED: "执行已完成",
            ExecutionActivityStage.FAILED: "执行失败",
            ExecutionActivityStage.CANCELLED: "执行已取消",
        }
        failure_labels = {
            ExecutionFailureCode.LOCAL_START_FAILED: "本地执行器启动失败",
            ExecutionFailureCode.HANDSHAKE_FAILED: "执行握手失败",
            ExecutionFailureCode.START_EVIDENCE_REJECTED: "启动证据未获接受",
            ExecutionFailureCode.CHILD_REAP_FAILED: "子进程回收未能确认",
            ExecutionFailureCode.COLLECTION_PENDING: "执行结果仍待收集",
            ExecutionFailureCode.TERMINATED: "执行进程被终止",
            ExecutionFailureCode.NONZERO_EXIT: "执行命令返回非零状态",
            ExecutionFailureCode.EXECUTOR_FAILED: "执行器报告失败",
            ExecutionFailureCode.PROJECTION_FAILED: "结果投影失败",
            ExecutionFailureCode.LEGACY_UNKNOWN: "历史原因未记录",
            ExecutionFailureCode.EXECUTOR_LOST: "执行进程已不在（主控重启后核对）",
        }
        success = {
            ExecutionActivityStage.PROJECTED,
            ExecutionActivityStage.CHECKPOINTED,
            ExecutionActivityStage.SUCCEEDED,
        }
        warning = {
            ExecutionActivityStage.BLOCKED,
            ExecutionActivityStage.PENDING,
            ExecutionActivityStage.CANCELLED,
        }
        failure_code = activity.failure.code if activity.failure else None
        description = (
            failure_labels[failure_code]
            if failure_code is not None
            else f"canonical 事件：{activity.event_type}"
        )
        tone = (
            "error"
            if activity.stage is ExecutionActivityStage.FAILED
            else "warning"
            if activity.stage in warning
            else "success"
            if activity.stage in success
            else "default"
        )
        return PmCockpitActivity(
            project_id=project_id,
            mission_id=mission.mission_id,
            work_id=work_id,
            run_id=activity.run_id,
            operation_id=activity.operation_id,
            stage=activity.stage,
            title=titles[activity.stage],
            description=description,
            occurred_at=activity.occurred_at.isoformat(),
            tone=tone,
            failure_code=failure_code,
        )

    def _evidence_currency(
        self, mission: Mission | None
    ) -> tuple[PmCockpitEvidenceCurrency, str]:
        """Judge evidence currency only at the acceptance gate, by the facade's own checks."""
        not_applicable = PmCockpitEvidenceCurrency.NOT_APPLICABLE
        if mission is None:
            return not_applicable, "暂无进行中的需求。"
        if mission.state is MissionState.ACCEPTED:
            return not_applicable, "验收已记录，验证证据已封存。"
        if mission.state in _TERMINAL_MISSION_STATES:
            return not_applicable, "该需求已结束，证据仅供追溯。"
        if mission.state is not MissionState.ACCEPTANCE_PENDING:
            return not_applicable, "尚未进入验收阶段，暂无需核验。"
        try:
            reason = self._real_facade().acceptance_gate_reason(
                mission.mission_id
            )
        except PmFacadeError as error:
            return PmCockpitEvidenceCurrency.NOT_CURRENT, _clip(str(error))
        except (ContinuityStoreError, sqlite3.Error, OSError, ValueError):
            return PmCockpitEvidenceCurrency.NOT_CURRENT, _UNVERIFIABLE_REASON
        if reason:
            return PmCockpitEvidenceCurrency.NOT_CURRENT, _clip(reason)
        return PmCockpitEvidenceCurrency.CURRENT, ""

    def _first_claim_issue(self, mission: Mission, run: RunItem | None, facts: _ProjectFacts) -> str:
        """The card and drawer only review routing before the first desk claim."""
        if (
            mission.state not in {MissionState.ACTIVE, MissionState.AWAITING_APPROVAL}
            or not mission.authority.routing.allowed_providers
            or run is not None
            or facts.runs_by_work.get(mission.root_work_id or "")
            or self._store.get_execution_intent("desk:" + mission.mission_id) is not None
        ):
            return ""
        return project_claim_role(self._control_root, mission.subject_project_id)[1]

    def _resume(
        self,
        mission: Mission | None,
        work: WorkItem | None,
        run: RunItem | None,
        facts: _ProjectFacts,
        currency: PmCockpitEvidenceCurrency,
        currency_reason: str,
    ) -> PmCockpitResume:
        """Return the single legal next step; never a way to start or restart anything."""
        state = PmCockpitResumeState
        action = CockpitUserAction

        def resume(
            value: PmCockpitResumeState, user_action: CockpitUserAction, reason: str
        ) -> PmCockpitResume:
            return PmCockpitResume(state=value, user_action=user_action, reason=_clip(reason))

        if mission is not None and mission.state is MissionState.ACCEPTED:
            return resume(
                state.WAITING_FOR_USER,
                action.RETRY_SYNC,
                "验收已记录，变更单与台账尚未同步完成；可重试同步，完成前不会显示为已完成。",
            )
        if mission is None or mission.state in _TERMINAL_MISSION_STATES:
            return resume(state.NO_ACTIVE_WORK, action.NONE, "暂无进行中的需求。")
        if self._is_blocked(mission, work, facts.runs_by_work):
            return resume(
                state.NEEDS_REVIEW,
                action.REVIEW_ESCALATION,
                "存在需要您决策的阻塞事项；不会自动重复启动。",
            )
        if mission.authority.routing.allowed_providers and mission.state is MissionState.AWAITING_APPROVAL:
            return resume(state.WAITING_FOR_USER, action.NONE, "工单已批准，等待负责人在任务看板选择。")
        if mission.state is MissionState.AWAITING_APPROVAL:
            return resume(
                state.WAITING_FOR_USER,
                action.CONFIRM_START,
                "等待您确认开工；确认前不会创建或启动任何执行。",
            )
        if self._is_start_ready(mission):
            return resume(state.WAITING_FOR_USER, action.CONFIRM_START, _START_READY_REASON)
        if mission.state is MissionState.DRAFT:
            return resume(state.NO_ACTIVE_WORK, action.NONE, "需求仍在准备阶段，尚无可执行内容。")
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            if currency is PmCockpitEvidenceCurrency.CURRENT:
                proof = ApprovalProofService(self._control_root).cockpit_readiness()
                if proof.status == "BLOCKED":
                    return resume(state.NEEDS_REVIEW, action.NONE, proof.reason)
                if proof.status == "PIN_REQUIRED":
                    return resume(state.WAITING_FOR_USER, action.CONFIRM_ACCEPTANCE, proof.reason)
                return resume(
                    state.WAITING_FOR_USER,
                    action.CONFIRM_ACCEPTANCE,
                    "验证证据与当前内容一致，可确认最终验收。",
                )
            return resume(
                state.NEEDS_REVIEW,
                action.REVIEW_ESCALATION,
                f"验收证据不能确认：{currency_reason}",
            )
        if mission.state is MissionState.ACTIVE:
            try:
                issue = self._first_claim_issue(mission, run, facts)
            except (ContinuityStoreError, sqlite3.Error, OSError, ValueError):
                return resume(state.NEEDS_REVIEW, action.NONE, "领取记录无法核验，请负责人核对原工单。")
            if issue:
                return resume(state.NEEDS_REVIEW, action.NONE, issue)
            return self._resume_active(run, facts)
        return resume(
            state.NEEDS_REVIEW,
            action.REVIEW_ESCALATION,
            "当前状态无法确认，已保留现场；请向 PM 说明。",
        )

    @staticmethod
    def _resume_active(run: RunItem | None, facts: _ProjectFacts) -> PmCockpitResume:
        monitoring = (PmCockpitResumeState.MONITORING, CockpitUserAction.NONE)
        review = (PmCockpitResumeState.NEEDS_REVIEW, CockpitUserAction.REVIEW_ESCALATION)
        if run is None or run.state is RunState.SUCCEEDED:
            state, action = monitoring
            reason = "已授权，等待执行或验证流转，无需操作。"
        elif run.state is RunState.READY:
            claim_review = facts.start_claim_reviews.get(run.run_id)
            if claim_review is None:
                state, action = monitoring
                reason = "尚无启动确认。"
            else:
                state, action = review
                reason = claim_review.reason
        elif run.state is RunState.PENDING:
            state, action = review
            reason = "执行结果仍待核验；为避免重复执行，不会自动重试。"
        elif run.state in {RunState.FAILED, RunState.CANCELLED}:
            state, action = review
            reason = "最近一次执行未完成；需要您决定是否重新授权，不会自动重试。"
        elif run.run_id in facts.started_run_ids:
            state, action = monitoring
            reason = "执行已启动，驾驶舱正在处理，无需操作。"
        else:
            state, action = review
            reason = "已有执行记录，但无法证明进程已启动；为避免重复执行，不会自动重启。"
        return PmCockpitResume(state=state, user_action=action, reason=_clip(reason))

    def _empty_evidence(self, project_id: str, note: str) -> PmCockpitEvidence:
        return PmCockpitEvidence(
            project_id=project_id,
            read_set=self._read_set(),
            work_graph=(),
            checkpoints=(),
            verification_evidence=(),
            status_note=note,
        )

    @staticmethod
    def _primary_mission(missions: tuple[Mission, ...]) -> Mission | None:
        """The card in hand first, then one waiting for the user, then a parked one (TD-071), then the latest closed."""

        for wanted in (
            {MissionState.ACTIVE},
            {
                MissionState.ACCEPTANCE_PENDING,
                MissionState.BLOCKED,
                MissionState.AWAITING_APPROVAL,
                MissionState.DRAFT,
            },
            {MissionState.PARKED},
        ):
            found = next((mission for mission in missions if mission.state in wanted), None)
            if found is not None:
                return found
        return missions[0] if missions else None

    @staticmethod
    def _primary_work(mission: Mission | None, works: tuple[WorkItem, ...]) -> WorkItem | None:
        if mission and mission.root_work_id:
            for work in works:
                if work.work_id == mission.root_work_id:
                    return work
        return next(
            (
                work
                for work in works
                if work.state
                not in {WorkState.ACCEPTED, WorkState.CLOSED, WorkState.CANCELLED}
            ),
            None,
        )

    @staticmethod
    def _is_blocked(
        mission: Mission | None,
        work: WorkItem | None,
        runs_by_work: dict[str, tuple[RunItem, ...]],
    ) -> bool:
        return bool(
            mission and mission.state is MissionState.BLOCKED
        ) or bool(work and work.state is WorkState.BLOCKED) or bool(
            work
            and any(
                run.state.value == "BLOCKED"
                for run in runs_by_work.get(work.work_id, ())
            )
        )

    @staticmethod
    def _milestone(mission: Mission | None) -> str:
        if mission is None:
            return "需求准备"
        labels = {
            MissionState.DRAFT: "需求准备",
            MissionState.AWAITING_APPROVAL: "等待开工确认",
            MissionState.ACTIVE: "系统执行",
            MissionState.BLOCKED: "等待决策",
            MissionState.PARKED: "搁着（断点已记）",
            MissionState.ACCEPTANCE_PENDING: "等待验收确认",
            MissionState.ACCEPTED: "验收已记录，待同步",
            MissionState.CLOSED: "已关闭",
            MissionState.CANCELLED: "已取消",
        }
        return labels[mission.state]

    @staticmethod
    def _progress(
        mission: Mission | None,
        work: WorkItem | None,
        runs_by_work: dict[str, tuple[RunItem, ...]],
        started_run_ids: frozenset[str],
    ) -> str:
        if mission is None:
            return "未启动"
        if (
            mission.state is MissionState.ACTIVE
            and work
            and work.state is WorkState.IN_PROGRESS
            and any(
                run.run_id in started_run_ids
                for run in runs_by_work.get(work.work_id, ())
            )
        ):
            return "执行中"
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            return "等待验收"
        return PmCockpitService._milestone(mission)

    @staticmethod
    def _verification(
        mission: Mission | None,
        work: WorkItem | None,
        runs_by_work: dict[str, tuple[RunItem, ...]],
    ) -> str:
        if mission and mission.state is MissionState.ACCEPTANCE_PENDING:
            return "验证已完成，等待您的验收确认"
        if mission and mission.state in {MissionState.ACCEPTED, MissionState.CLOSED}:
            return "已保存验证证据"
        if work and work.state is WorkState.VERIFYING:
            return "正在验证"
        if work and any(
            run.state.value == "VERIFYING"
            for run in runs_by_work.get(work.work_id, ())
        ):
            return "正在验证"
        return "尚无验证结论" if mission is None else "等待执行验证"

    @staticmethod
    def _risk(mission: Mission | None, blocked: bool) -> str:
        if blocked:
            return "高：存在需要您决策的阻塞事项"
        if mission is None:
            return "低：尚未开始"
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            return "低：仅等待最终验收"
        if mission.state is MissionState.ACCEPTED:
            return "中：验收已记录，变更单与台账尚未同步"
        return "低：在既定授权范围内"

    @staticmethod
    def _is_start_ready(mission: Mission) -> bool:
        """A DRAFT Mission created by an approved planning card may be started by the user."""

        routing = mission.authority.routing
        return (
            mission.state is MissionState.DRAFT
            and routing.required_worktree_mode is WorktreeMode.ISOLATED
            and bool(routing.approved_model)
            and bool(routing.allowed_execution_adapters)
        )

    @staticmethod
    def _next_action(mission: Mission | None, blocked: bool) -> tuple[CockpitUserAction, str]:
        if blocked:
            return CockpitUserAction.REVIEW_ESCALATION, "查看需要您决策的事项"
        if mission is None:
            return CockpitUserAction.NONE, "向 PM 描述您的需求"
        if mission.authority.routing.allowed_providers and mission.state is MissionState.AWAITING_APPROVAL:
            return CockpitUserAction.NONE, "请在任务看板选择这张工单"
        if mission.state is MissionState.AWAITING_APPROVAL or PmCockpitService._is_start_ready(mission):
            return CockpitUserAction.CONFIRM_START, "确认开始执行"
        if mission.state is MissionState.ACCEPTANCE_PENDING:
            return CockpitUserAction.CONFIRM_ACCEPTANCE, "确认最终验收"
        if mission.state is MissionState.ACTIVE:
            return CockpitUserAction.NONE, "无需操作，驾驶舱正在处理"
        if mission.state is MissionState.ACCEPTED:
            return CockpitUserAction.RETRY_SYNC, "重试台账同步"
        return CockpitUserAction.NONE, "向 PM 描述下一项需求"

    def _read_set(self) -> tuple[str, ...]:
        personal = personal_state_root(self._control_root)
        paths = []
        if self._registry_path.is_file():
            paths.append(self._relative(self._registry_path))
        elif personal is not None:
            paths.append(str(personal / "identity.json"))
        if self._store.ledger_exists():
            paths.append(str(self._store.db_path) if personal else self._relative(self._store.db_path))
        return tuple(paths)

    @staticmethod
    def _state_label(value: str) -> str:
        return {
            "PLANNED": "待安排",
            "READY": "已授权",
            "IN_PROGRESS": "执行中",
            "BLOCKED": "已阻塞",
            "VERIFYING": "验证中",
            "ACCEPTED": "已验收",
            "CLOSED": "已关闭",
            "CANCELLED": "已取消",
            "RUNNING": "执行中",
            "SUCCEEDED": "已完成",
            "FAILED": "失败",
        }.get(value, value)

    def _project_name(self, mapping: WorkspaceProjectMapping) -> str:
        if mapping.project_root == ".":
            return self._control_root.name
        leaf = Path(mapping.project_root).name
        prefix = f"{mapping.project_id}_"
        return leaf.removeprefix(prefix).replace("_", " ") or mapping.project_id

    def _relative(self, path: Path) -> str:
        self._require_workspace_path(path)
        return path.relative_to(self._control_root).as_posix()

    def _require_workspace_path(self, path: Path) -> None:
        try:
            path.relative_to(self._control_root)
        except ValueError as error:
            raise PmCockpitError("驾驶舱拒绝读取工作空间外的路径。") from error


def ledger_busy(error: BaseException) -> bool:
    """Whether ``error`` (or anything it was raised from) says the ledger was read-only or locked."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 16:
        seen.add(id(current))
        if isinstance(current, PermissionError):
            return True
        if isinstance(current, (sqlite3.OperationalError, ContinuityStoreError)):
            text = str(current).lower()
            if any(marker in text for marker in _LEDGER_BUSY_MARKERS):
                return True
        current = current.__cause__ or current.__context__
    return False


def closure_failure_message(error: BaseException) -> str:
    """Fixed sentence for a closure that raised: the reason class and the next step, never paths."""
    return _LEDGER_BUSY_MESSAGE if ledger_busy(error) else _CLOSE_UNEXPECTED_MESSAGE
