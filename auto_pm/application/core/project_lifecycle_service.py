"""Project archive and reactivate (CHG-SCPT-2026-652): the checks, the dry-run plan and the one registry field they flip.

Archiving only sets the project's status in the Workspace Registry to ``archived``; the folder, the ID and the path
stay where they are.  Before that, five things are checked and any one of them refuses (fail closed: a ledger, Git or
inbox that cannot be read also refuses):

1. no open Mission, Work or Run            (``project_delete_guard.open_work_blockers``, reused)
2. every CLOSED Mission has a COMPLETED closure record
3. no ACCEPTED Mission or Work that was never closed
4. no uncommitted change in the folder     (``project_delete_guard.uncommitted_blockers``, reused)
5. no open inbox item (PROPOSED or CONFIRMED, i.e. ``OPEN_INTAKE_STATUSES``)

Change orders that are not ``completed`` are listed as a hint only; they never refuse.

This module also builds the ``deleted`` rows ``project list --status deleted`` shows: a deleted project's folder is in
the recycle area, so a directory scan cannot find it and the rows come from the registry instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from auto_pm.application.core.pm_intake_service import PmIntakeService
from auto_pm.application.core.project_delete_guard import (
    list_recycled,
    open_work_blockers,
    uncommitted_blockers,
)
from auto_pm.application.core.workspace_registry_service import (
    StatusChange,
    WorkspaceRegistryError,
    WorkspaceRegistryService,
)
from auto_pm.contracts.continuity import WorkState
from auto_pm.contracts.mission import MissionState
from auto_pm.contracts.workspace_context import status_label
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.infrastructure.continuity_store import ContinuityStore

log = logging.getLogger(__name__)

#: Statuses ``project archive`` accepts as a starting point (an entry with no status counts as ``active``).
ARCHIVABLE_STATUSES: tuple[str, ...] = ("active", "paused")

CHECK_OPEN_WORK = "卡全关"
CHECK_CLOSURE = "收口走完"
CHECK_ACCEPTED = "没有已验收没收口的卡"
CHECK_UNCOMMITTED = "没有没提交的改动"
CHECK_INBOX = "收件箱没有待处理条目"

ADVICE_OPEN_WORK = (
    "怎么办：先把这些卡做完并验收收口，或由用户决定作废，再来归档；"
    "pm missions --pid <项目编号> 能看这个项目的卡都在哪一栏"
)
ADVICE_INBOX = (
    "怎么办：先把这些条目处理掉再归档——待确认的由用户确认（pm inbox confirm）或拒绝（pm inbox reject），"
    "已确认的排进计划或拒绝；待整理记录请 AI 先整理成正式条目（pm inbox add --from-note <NOTE-ID>），"
    "再由用户确认或拒绝；pm inbox list 能看全部"
)
#: 开着的卡那一项的原因来自 ``open_work_blockers``（和 project delete 共用，不改它的文字），状态码是英文；
#: 归档时在“怎么办”后面把出现了的状态码用中文注一遍。
OPEN_STATE_LABELS: dict[str, str] = {
    "DRAFT": "草稿",
    "AWAITING_APPROVAL": "待批准",
    "ACTIVE": "在干",
    "BLOCKED": "卡住",
    "PARKED": "搁着",
    "ACCEPTANCE_PENDING": "待验收",
    "PLANNED": "已计划",
    "READY": "待开工",
    "IN_PROGRESS": "在干",
    "VERIFYING": "验证中",
    "RUNNING": "在跑",
    "PENDING": "等待中",
}


def _open_work_advice(problems: tuple[str, ...]) -> str:
    text = "\n".join(problems)
    seen = [f"{code} {label}" for code, label in OPEN_STATE_LABELS.items() if f"（{code}" in text]
    return ADVICE_OPEN_WORK + (f"。状态码：{'、'.join(seen)}" if seen else "")


#: 收件箱状态码旁边的中文；只有这两种算“待处理”（``OPEN_INTAKE_STATUSES``）。
INBOX_STATUS_LABELS: dict[str, str] = {"PROPOSED": "待确认", "CONFIRMED": "已确认，还没排进计划"}


class ProjectLifecycleError(RuntimeError):
    """The project cannot be archived or reactivated; nothing was written."""


@dataclass(frozen=True)
class LifecycleCheck:
    """One of the five archive checks: its name and what it found (nothing found means it passed)."""

    name: str
    problems: tuple[str, ...]
    advice: str = ""  # 这一项不过时怎么办（给人看的一句话）；通过时不显示

    @property
    def passed(self) -> bool:
        return not self.problems


@dataclass(frozen=True)
class LifecyclePlan:
    """What ``archive`` / ``reactivate`` would do; ``refusal`` or a failed check means it must not be written."""

    project_id: str
    status_before: str
    status_after: str
    refusal: str = ""
    checks: tuple[LifecycleCheck, ...] = ()
    change_hints: tuple[str, ...] = ()

    @property
    def blockers(self) -> tuple[str, ...]:
        """Every reason not to write, each led by the check it comes from."""

        found = [self.refusal] if self.refusal else []
        found += [f"{check.name}：{problem}" for check in self.checks for problem in check.problems]
        return tuple(found)

    @property
    def change_line(self) -> str:
        return (
            f"登记表里 {self.project_id} 的项目状态："
            f"{status_label(self.status_before)} → {status_label(self.status_after)}（别的栏、别的项目不动，目录不搬）"
        )


@dataclass(frozen=True)
class DeletedProject:
    """One registry entry whose status is ``deleted`` and whether its folder is still in the recycle area."""

    project_id: str
    project_root: str
    kind: str
    restorable: bool

    @property
    def hint(self) -> str:
        if self.restorable:
            return f"可以用 project restore {self.project_id} 搬回"
        return "回收区里找不到（可能已手工清掉）"


def closure_blockers(control_root: str | Path, project_id: str) -> list[str]:
    """CLOSED Missions of the project whose closure record is not COMPLETED (stuck at PREPARED, or missing)."""

    try:
        store = ContinuityStore(control_root)
        if not store.db_path.is_file():
            return []
        return [
            f"Mission {mission.mission_id} 已关（CLOSED），但收口记录不是 COMPLETED"
            "（停在 PREPARED，或者查不到收口记录）；这类卡现在还没有命令能把收口补走完（缺陷 D-340，待修），"
            "请把卡号交给主执行，这个项目先不归档"
            for mission in store.list_missions(project_id, include_terminal=True)
            if mission.state is MissionState.CLOSED and not store.has_completed_closure(mission.mission_id)
        ]
    except Exception as error:  # 读不出来一律不放行
        return [f"读不出本机账本，无法确认收口有没有走完：{error}"]


def accepted_blockers(control_root: str | Path, project_id: str) -> list[str]:
    """ACCEPTED Missions and Work of the project: accepted but never closed, which the open-work check lets through."""

    advice = "先在驾驶舱点确认验收收口，或用 pm close"
    try:
        store = ContinuityStore(control_root)
        if not store.db_path.is_file():
            return []
        found = [
            f"Mission {mission.mission_id} 已验收（ACCEPTED）还没收口；{advice}"
            for mission in store.list_missions(project_id, include_terminal=True)
            if mission.state is MissionState.ACCEPTED
        ]
        found += [
            f"Work {work.work_id} 已验收（ACCEPTED）还没收口；{advice}"
            for work in store.list_works(project_id, include_terminal=True)
            if work.state is WorkState.ACCEPTED
        ]
        return found
    except Exception as error:  # 读不出来一律不放行
        return [f"读不出本机账本，无法确认有没有已验收没收口的卡：{error}"]


def inbox_blockers(control_root: str | Path, project_id: str) -> list[str]:
    """Open inbox items (PROPOSED 待确认, CONFIRMED 待处理) and raw notes of the project; anything unreadable also blocks."""

    try:
        items = PmIntakeService(control_root).list_items(project_id)
    except Exception as error:  # 读不出来一律不放行
        return [f"读不出收件箱，无法确认有没有待处理条目：{error}"]
    found = [
        f"收件箱条目 {item.item_id}（{item.status.value} {INBOX_STATUS_LABELS.get(item.status.value, '待处理')}）：{item.title}"
        for item in items
    ]
    try:  # D-357: a raw note is somebody's words nobody has looked at yet; it blocks like an open item (a triaged one does not)
        notes = PmIntakeService(control_root).list_notes(project_id)
    except Exception as error:  # 读不出来一律不放行
        return [*found, f"读不出待整理记录，无法确认有没有还没整理的：{error}"]
    return [*found, *(f"待整理记录 {note.note_id}（还没整理成正式条目）：{note.title}" for note in notes)]


def open_change_hints(workspace_root: str | Path, project_id: str) -> list[str]:
    """Hint only, never a refusal: the project's change orders that are not ``completed`` (number and status)."""

    try:
        summaries = ChangeService(str(workspace_root)).list_change_requests(project_id)
    except Exception as error:
        return [f"读不出变更记录（{error}），请自己核对有没有没收口的变更单"]
    return sorted(
        f"{summary.change_number}（{summary.status}）" for summary in summaries if summary.status != "completed"
    )


def _open_work_check(control_root: str | Path, project_id: str) -> LifecycleCheck:
    problems = tuple(open_work_blockers(control_root, project_id))
    return LifecycleCheck(CHECK_OPEN_WORK, problems, _open_work_advice(problems))


def archive_checks(
    workspace_root: str | Path, project_id: str, project_path: str | Path, *, control_root: str | Path
) -> tuple[LifecycleCheck, ...]:
    """Run the five checks; read-only."""

    return (
        _open_work_check(control_root, project_id),
        LifecycleCheck(CHECK_CLOSURE, tuple(closure_blockers(control_root, project_id))),
        LifecycleCheck(CHECK_ACCEPTED, tuple(accepted_blockers(control_root, project_id))),
        LifecycleCheck(CHECK_UNCOMMITTED, tuple(uncommitted_blockers(workspace_root, project_path))),
        LifecycleCheck(CHECK_INBOX, tuple(inbox_blockers(control_root, project_id)), ADVICE_INBOX),
    )


def _registered_status(workspace_root: str | Path, project_id: str) -> tuple[str, str]:
    """(status, refusal): the entry's status as written, or why the registry cannot answer."""

    try:
        entry = WorkspaceRegistryService(workspace_root).find(project_id)
    except (WorkspaceRegistryError, OSError) as error:
        return "", f"读不出工作区登记表：{error}"
    if entry is None:
        return "", f"项目 {project_id} 不在工作区登记表里；先用 project register {project_id} 登记"
    return entry.status, ""


def plan_archive(
    workspace_root: str | Path, project_id: str, project_path: str | Path, *, control_root: str | Path | None = None
) -> LifecyclePlan:
    """Dry run of ``project archive``: status now, the five checks and the open change orders; writes nothing."""

    status, refusal = _registered_status(workspace_root, project_id)
    if not refusal and (status or "active") not in ARCHIVABLE_STATUSES:
        refusal = f"项目 {project_id} 现在的状态是“{status_label(status)}”，只有在研或暂停的项目能归档"
    return LifecyclePlan(
        project_id=project_id,
        status_before=status,
        status_after="archived",
        refusal=refusal,
        checks=archive_checks(workspace_root, project_id, project_path, control_root=control_root or workspace_root),
        change_hints=tuple(open_change_hints(workspace_root, project_id)),
    )


def plan_reactivate(workspace_root: str | Path, project_id: str) -> LifecyclePlan:
    """Dry run of ``project reactivate``: only an archived project can go back to active; writes nothing."""

    status, refusal = _registered_status(workspace_root, project_id)
    if not refusal and status != "archived":
        refusal = f"项目 {project_id} 现在的状态是“{status_label(status)}”，不是“已归档”，不能重新激活"
    return LifecyclePlan(project_id=project_id, status_before=status, status_after="active", refusal=refusal)


def apply_plan(workspace_root: str | Path, plan: LifecyclePlan) -> StatusChange:
    """Write the one status field a clean plan names; a plan with any blocker is refused here as well."""

    if plan.blockers:
        raise ProjectLifecycleError("；".join(plan.blockers))
    only_from = ARCHIVABLE_STATUSES if plan.status_after == "archived" else ("archived",)
    try:
        change = WorkspaceRegistryService(workspace_root).set_status(
            plan.project_id, plan.status_after, only_from=only_from
        )
    except (WorkspaceRegistryError, OSError) as error:
        raise ProjectLifecycleError(f"登记表没有改：{error}") from error
    if change is None or not change.written:
        raise ProjectLifecycleError(f"登记表里找不到项目 {plan.project_id}，没有改")
    return change


def record_status_change(action: str, change: StatusChange, approval_evidence_ref: str) -> None:
    """Audit log entry for a written archive / reactivate: project, status before and after, where the user said so."""

    from auto_pm.infrastructure.logging.audit import audit_log

    audit_log(
        action,
        project_id=change.project_id,
        status_before=change.before or "active",
        status_after=change.after,
        approval_evidence_ref=approval_evidence_ref,
    )


def deleted_projects(workspace_root: str | Path) -> list[DeletedProject]:
    """Registry entries whose status is ``deleted``, by project ID; read-only.

    A registry that is missing or cannot be read gives no rows and a logged warning, the same way ``project list``
    then shows every scanned project as unregistered.
    """

    try:
        entries = WorkspaceRegistryService(workspace_root).registry().projects
    except (WorkspaceRegistryError, OSError) as error:
        log.warning("读不出工作区登记表，列不出已删除的项目: %s", error)
        return []
    recycled = {item.project_id for item in list_recycled(workspace_root)}
    return sorted(
        (
            DeletedProject(item.project_id, item.project_root, item.kind, item.project_id in recycled)
            for item in entries
            if item.status == "deleted"
        ),
        key=lambda item: item.project_id,
    )
