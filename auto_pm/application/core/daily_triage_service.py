"""Route the daily desk through the existing project inbox and immutable planning workflow."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from auto_pm.application.core.agent_registry import registered_roster
from auto_pm.application.core.agent_worktree_service import BUILTIN_ROSTER, caller_agent
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.application.core.pm_triage_service import PmTriageService
from auto_pm.contracts.execution_adapter import ExecutionAdapterKind
from auto_pm.contracts.intake import (
    NOTE_ACTOR_NO_MARKER,
    NOTE_ACTOR_UNKNOWN,
    ChangeAction,
    DailyFiling,
    DailyRoute,
    Disposition,
    IntakeItem,
    IntakeKind,
    IntakeStatus,
    NoteStatus,
    TriageTicket,
    UrgentCriterion,
    parse_evidence,
)
from auto_pm.contracts.mission import MissionState
from auto_pm.contracts.plan_checklist import AcceptanceCheck, PlanChecklist, plan_checklist_problems
from auto_pm.contracts.pm_facade import PlanningExecutionGrant, PmIntent
from auto_pm.domain.change.track_classifier import ChangeTrackClassifier
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.ui.agent_handoff import installed_cli_argv

_ROUTE_LABEL = {
    DailyRoute.DISCUSSION: "保留讨论记录",
    DailyRoute.LOG: "登记本人已经完成的改动",
    DailyRoute.CARD: "保留一张供本人办理的轻卡",
    DailyRoute.FORMAL: "准备正式范围卡",
}


class _DailyScopeFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: tuple[str, ...] = ()
    declared: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    safety_circuit: Literal["", "是", "否"] = ""
    acceptance_checks: tuple[AcceptanceCheck, ...] = ()
    risks: tuple[str, ...] = ()
    rollback: str = ""
    non_goals: tuple[str, ...] = ()
    adapter: ExecutionAdapterKind
    approved_model: str
    allowed_providers: tuple[str, ...] = ()
    prerequisite_work_ids: tuple[str, ...] = ()


def _recommended_route(words: str) -> DailyRoute:
    # Only explicit requests to record/discuss may automatically end early. An
    # uncertain or actionable request stays on the formal path for human review.
    if words.lstrip().startswith(("只讨论", "仅讨论", "讨论：", "讨论:")):
        return DailyRoute.DISCUSSION
    if words.lstrip().startswith(("记日志：", "记日志:", "只记日志", "仅记日志")):
        return DailyRoute.LOG
    if words.lstrip().startswith(("我自己改", "我亲自改", "轻卡：", "轻卡:")):
        return DailyRoute.CARD
    return DailyRoute.FORMAL


def _actor() -> str:
    actor = caller_agent()
    return NOTE_ACTOR_UNKNOWN if actor == "?" else actor or NOTE_ACTOR_NO_MARKER


def _overview(item: IntakeItem) -> dict[str, Any]:
    filing, ticket = item.ticket.daily, item.ticket
    return {
        "project_id": item.project_id, "request_id": item.request_id, "title": item.title,
        "item_id": item.item_id, "ticket_hash": item.ticket_hash, "status": item.status.value,
        "kind": item.classification.kind.value, "original_words": ticket.original_words,
        "route": filing.route.value if filing else DailyRoute.FORMAL.value,
        "acceptance": list(filing.acceptance) if filing else [],
        "files": [entry[5:] for entry in ticket.evidence if entry.startswith("file:")],
        "evidence": list(ticket.evidence), "reason": ticket.rationale, "disposition": ticket.disposition.value,
        "created_at": item.created_at, "decided_at": item.decided_at, "decided_by": item.decided_by,
    }


class DailyTriageService:
    """The daily UI owns no queue or decisions of its own. All controls use the project inbox."""

    def __init__(self, control_root: str | Path, *, workspace_root: str | Path | None = None) -> None:
        self._root = Path(control_root).resolve()
        self._where = Path(workspace_root or self._root).resolve()
        self._inbox = PmIntakeService(self._where, control_root=self._root)
        self._triage = PmTriageService(self._root, intake=self._inbox)

    def record(self, project_id: str, original_words: str, *, request_id: str, kind: str = "ITERATION") -> dict:
        title = " ".join(original_words.split())[:120]
        note, _ = self._inbox.note(
            project_id=project_id, request_id=request_id, title=title, original_words=original_words,
            kind_hint=IntakeKind(kind), recorded_by=_actor(),
        )
        return note.model_dump(mode="json")

    def propose(
        self, project_id: str, note_id: str, *, route: str = "AUTO", files: Sequence[str] = (),
        acceptance: Sequence[str] = (), change_action: str = "MODIFY", domain: str = "",
        urgent_criterion: str = "",
    ) -> dict:
        note = next((n for n in self._inbox.list_notes(project_id, tuple(NoteStatus)) if n.note_id == note_id), None)
        if note is None:
            raise PmIntakeError("所选工程中找不到这条原话")
        selected = _recommended_route(note.original_words) if route == "AUTO" else DailyRoute(route)
        kind = note.kind_hint
        criterion = UrgentCriterion(urgent_criterion) if urgent_criterion else None
        if (kind == IntakeKind.URGENT) != bool(criterion):
            raise PmIntakeError("紧急事项须指定可核验的紧急判据，其他类型无需填写")
        if kind == IntakeKind.URGENT:
            selected = DailyRoute.FORMAL
        classification = self._inbox.classify(
            project_id, kind=kind, change_action=ChangeAction(change_action) if kind == IntakeKind.CHANGE else None,
            domain=domain, impact_scope=("SAFE",) if criterion == UrgentCriterion.SAFETY else (),
        )
        # Keep the immutable note as evidence even when this is a discussion with no files.
        evidence = [f"note:{note_id}"]
        for file in files:
            entry = f"file:{file}"
            parse_evidence(entry)
            evidence.append(entry)
        ticket = TriageTicket(
            original_words=note.original_words, affects=project_id,
            duplicate_check="收件箱按工程、标题和请求编号核对，拒绝重复占用。",
            evidence=tuple(evidence), urgent_criterion=criterion, disposition=Disposition.AFTER_CURRENT,
            rationale=f"建议{_ROUTE_LABEL[selected]}。当前在办任务的焦点保持原样。",
            alternatives=("可驳回此建议，或保留原话再讨论。",),
            cost_risk="分诊仅登记去向。工程改动仍需核对文件范围、风险与验收条件。",
            daily=DailyFiling(route=selected, acceptance=tuple(acceptance)),
        )
        actor = _actor()
        item, _ = self._inbox.propose(
            request_id=note.request_id, project_id=project_id, title=note.title, classification=classification,
            ticket=ticket, proposed_by=actor, from_note=note_id, triaged_by=actor,
        )
        return _overview(item)

    def queue(self, project_id: str) -> dict:
        view = self._triage.report(project_id)
        items = {item.item_id: item for item in self._inbox.list_items(project_id, tuple(IntakeStatus))}
        ordered_ids = dict.fromkeys(entry.item_id for entry in (*view.decide_now, *view.ready_queue))
        ordered_ids.update(dict.fromkeys(items))
        return {
            "notes": [n.model_dump(mode="json") for n in self._inbox.list_notes(project_id)],
            "items": [_overview(items[item_id]) for item_id in ordered_ids if item_id in items],
            "focus": [card.model_dump(mode="json") for card in view.focus],
        }

    def _selected(self, project_id: str, item_id: str) -> IntakeItem:
        item = self._inbox.get(item_id)
        if item.project_id != project_id:
            raise PmIntakeError("所选条目与工程不符")
        return item

    def decide(self, project_id: str, item_id: str, ticket_hash: str, *, pin: str, reject: bool = False) -> dict:
        self._selected(project_id, item_id)
        method = self._inbox.reject if reject else self._inbox.confirm
        return _overview(method(item_id, ticket_hash=ticket_hash, pin=pin))

    def prefill(self, project_id: str, item_id: str) -> dict:
        item = self._selected(project_id, item_id)
        if item.status not in (IntakeStatus.CONFIRMED, IntakeStatus.PLANNED):
            raise PmIntakeError("只有确认进入正式办理的原分诊单可编七栏")
        request_id = item.plan_request_id or item.request_id
        row = _overview(item)
        prefix = self._inbox.registered_relative_path(project_id)
        # File evidence on a legacy ticket can be a reference without permission to edit.
        scopes = []
        if item.ticket.daily:
            for name in row["files"]:
                relative = Path(name)
                scopes.append((relative if relative.is_relative_to(prefix) else prefix / relative).as_posix())
        filing = item.classification
        track = ChangeTrackClassifier.classify(
            domain=filing.domain, nature=filing.business_nature, scope=filing.impact_scope, changed_files=scopes,
        ).value
        try:
            specs = PmFacadeService(self._root).project_spec_sources(project_id)
            spec_problem = ""
        except PmFacadeError as error:
            specs, spec_problem = (), str(error)
        try:
            providers = sorted(BUILTIN_ROSTER.keys() | registered_roster(self._root).keys())
            roster_problem = ""
        except (RuntimeError, OSError, ValueError) as error:
            providers, roster_problem = [], f"本工作室 Agent 名册暂不可读：{error}"
        criteria = row["acceptance"]
        problems = list(plan_checklist_problems(
            PlanChecklist(original_request=item.ticket.original_words),
            declared=scopes, scope=scopes, risks=(), acceptance_criteria=criteria, original_words=item.ticket.original_words,
        ))
        if not criteria:
            problems.append("⑤请补充可判定的验收标准及配套命令和退出码")
        argv = [*installed_cli_argv(str(self._where), str(self._root)), "pm", "plan",
                "--project-id", project_id, "--request-id", request_id, "--inbox-id", item.item_id,
                "--objective", item.ticket.original_words, "--original-request", item.ticket.original_words]
        for flag, values in (("--scope", scopes), ("--declared-dirty", scopes), ("--acceptance", criteria)):
            for value in values:
                argv.extend([flag, value])
        return {
            "project_id": project_id, "request_id": request_id, "inbox_id": item.item_id, "ticket_hash": item.ticket_hash,
            "kind": filing.kind.value, "domain": filing.domain, "track": track, "route": "FORMAL",
            "original_words": item.ticket.original_words, "objective": item.ticket.original_words,
            "acceptance_criteria": criteria, "scope": scopes, "declared": list(scopes), "safety_circuit": "",
            "acceptance_checks": [], "risks": [], "rollback": "", "spec_sources": list(specs),
            "spec_problem": spec_problem, "missing": problems,
            "available_providers": providers, "roster_problem": roster_problem,
            "handoff": {"argv_prefix": argv, "missing": problems,
                        "required_execution_options": ["--non-goal", "--adapter", "--approved-model"]},
        }

    def desk_handoff(self, project_id: str, mission_id: str) -> dict:
        """Identify the approved order from its Mission and Decision, including orders created by the CLI."""
        from auto_pm.infrastructure.desk_store import DeskStore

        self._inbox.require_selected_project(project_id)
        scope = PmFacadeService(self._root, execution_root=self._where).recover_planning_scope_card(mission_id)
        store = DeskStore(self._root)
        try:
            approved, mission, work = store.approved_order(project_id, scope.request_id)
        finally:
            store.close_read_snapshot()
        providers = approved.execution_grant.allowed_providers
        if (not providers or scope.plan_hash != approved.plan_hash or mission.mission_id != mission_id
                or providers != mission.authority.routing.allowed_providers):
            raise PmIntakeError("当前看板条目没有匹配的授权主办工单，请刷新并核对原范围卡")
        if mission.state not in {MissionState.AWAITING_APPROVAL, MissionState.ACTIVE, MissionState.PARKED,
                                 MissionState.BLOCKED, MissionState.ACCEPTANCE_PENDING}:
            raise PmIntakeError("当前工单已结束或尚未批准")
        return {
            "schema_version": "agent-desk-handoff.v1", "allowed_providers": list(providers), "project_id": project_id,
            "request_id": approved.request_id, "plan_hash": approved.plan_hash, "mission_id": mission_id,
            "work_id": work.work_id,
            "argv": [*installed_cli_argv(str(self._where), str(self._root)), "agent", "desk", "orient",
                     "--project-id", project_id, "--request-id", approved.request_id],
        }

    def submit_scope(
        self, project_id: str, item_id: str, ticket_hash: str, fields: dict[str, Any],
    ) -> dict[str, Any]:
        """File the confirmed item's seven-field proposal for human review. No execution is granted."""
        item = self._selected(project_id, item_id)
        if item.ticket_hash != ticket_hash:
            raise PmIntakeError("所选分诊单的摘要已改变，请刷新后再提交")
        if item.status not in (IntakeStatus.CONFIRMED, IntakeStatus.PLANNED):
            raise PmIntakeError("只有已确认的正式分诊单可以编范围卡")
        form = self.prefill(project_id, item_id)
        known = {key: form[key] for key in ("scope", "declared", "acceptance_criteria")}
        entry = _DailyScopeFields.model_validate({**known, **fields})
        if set(entry.allowed_providers) - set(form["available_providers"]):
            raise PmIntakeError(form["roster_problem"] or "授权主办不在本工作室当前有效的名册中")
        if not set(form["acceptance_criteria"]).issubset(entry.acceptance_criteria):
            raise PmIntakeError("正式方案须保留原分诊单的已知验收条件")
        prefix = self._inbox.registered_relative_path(project_id)
        for path in (*entry.scope, *entry.declared):
            parse_evidence(f"file:{path}")
            if not Path(path).is_relative_to(prefix):
                raise PmIntakeError("申报的范围不在原分诊工程内")
            require_safe_workspace_path(self._root / prefix, self._root / path, label="范围文件")
        intent = PmIntent(subject_project_id=project_id, request_id=form["request_id"], objective=form["objective"],
                          acceptance_criteria=entry.acceptance_criteria)
        facade = PmFacadeService(self._root, execution_root=self._where)
        options = dict(
            scope_paths=entry.scope, risks=entry.risks, non_goals=entry.non_goals, classification=item.classification,
            intake_item_id=item_id, execution_grant=PlanningExecutionGrant(
                adapter=entry.adapter, approved_model=entry.approved_model, declared_dirty_paths=entry.declared,
                allowed_providers=entry.allowed_providers, prerequisite_work_ids=entry.prerequisite_work_ids,
                plan_checklist=PlanChecklist(original_request=item.ticket.original_words,
                    safety_circuit=entry.safety_circuit, acceptance_checks=entry.acceptance_checks, rollback=entry.rollback),
            ),
        )
        # Validate first so an incomplete form does not pin its identity or create a change.
        facade.check_planning_request(intent, **options)
        facade.create_planning_draft(intent)
        submitted = facade.submit_planning_scope_card(intent.request_id, submitted_by="驾驶舱日常分诊", **options)
        card = submitted.card
        return {
            "request_id": card.request_id, "project_id": project_id, "inbox_id": item.item_id,
            "change_id": card.change_id, "plan_hash": card.plan_hash, "revision": submitted.revision,
            "status": submitted.approval_stage.value,
            "track": ChangeTrackClassifier.classify(domain=item.classification.domain,
                nature=item.classification.business_nature, scope=item.classification.impact_scope,
                changed_files=entry.declared).value,
        }
