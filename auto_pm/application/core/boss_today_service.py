"""Read-only daily boss briefing projecting the exact decisions waiting on the user."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_intake_service import PmIntakeError
from auto_pm.contracts.pm_cockpit import CockpitUserAction, PmCockpitSnapshot
from auto_pm.infrastructure.continuity_store import ContinuityStoreError
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError

_KIND_LABELS = {
    "accept": "待你验收",
    "approve_scope": "待你批范围",
    "confirm_triage": "待你确分诊",
    "raw_note": "待整理原话",
    "focus_mission": "待选当前任务",
}


class BossTodayError(RuntimeError):
    """Raised when the boss daily briefing cannot resolve the requested project."""


class BossTodayService:
    """Summarize what needs the owner's decision right now, strictly read-only."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        control_root: str | Path | None = None,
    ) -> None:
        self._workspace_root = Path(workspace_root).resolve()
        self._control_root = Path(control_root or self._workspace_root).resolve()

    def report(self, *, project_id: str = "") -> dict[str, Any]:
        snapshot: PmCockpitSnapshot = PmCockpitService(
            self._workspace_root,
            control_root=self._control_root,
        ).snapshot()
        notices = list(snapshot.notices)
        projects = list(snapshot.projects)
        selected = project_id.strip()
        if selected:
            projects = [card for card in projects if card.project_id == selected]
            if not projects:
                raise BossTodayError(
                    f"工作空间未找到已登记项目：{selected}"
                    "（个人单工程请先运行 `auto-pm -w <工程目录> studio open` 绑定个人工作区）"
                )
        allowed_ids = {card.project_id for card in projects}
        needs_studio_open = not projects and not selected

        attention: list[dict[str, Any]] = []
        active: list[dict[str, Any]] = []
        workspace_arg = f'"{self._workspace_root}"'

        # 1. Final user acceptance (highest priority: work is already verified and waiting to close).
        for card in projects:
            if card.user_action is CockpitUserAction.CONFIRM_ACCEPTANCE and card.mission_id:
                attention.append(
                    {
                        "priority": 1,
                        "kind": "accept",
                        "label": _KIND_LABELS["accept"],
                        "project_id": card.project_id,
                        "project_name": card.project_name,
                        "mission_id": card.mission_id,
                        "title": card.mission,
                        "detail": card.verification,
                        "actionable": not card.needs_policy_repair,
                        "blocked_reason": card.next_user_action if card.needs_policy_repair else "",
                        "command": f"auto-pm -w {workspace_arg} pm accept --mission-id {card.mission_id}",
                    }
                )

        # 2. Pending scope cards awaiting owner approval.
        for pending in snapshot.pending_cards:
            if pending.project_id not in allowed_ids:
                continue
            attention.append(
                {
                    "priority": 2,
                    "kind": "approve_scope",
                    "label": _KIND_LABELS["approve_scope"],
                    "project_id": pending.project_id,
                    "project_name": pending.project_name,
                    "request_id": pending.request_id,
                    "plan_hash": pending.plan_hash,
                    "title": pending.objective,
                    "detail": "、".join(pending.scope_paths),
                    "providers": list(pending.allowed_providers),
                    "actionable": pending.can_approve,
                    "blocked_reason": pending.approve_blocked_reason,
                    "command": (
                        f"auto-pm -w {workspace_arg} pm approve"
                        f" --request-id {pending.request_id} --plan-hash {pending.plan_hash}"
                    ),
                }
            )

        # 3. Inbox triage proposals and raw notes waiting on confirmation or triage.
        triage = DailyTriageService(self._control_root, workspace_root=self._workspace_root)
        for card in projects:
            try:
                queue = triage.queue(card.project_id)
            except (PmIntakeError, ContinuityStoreError, PersonalWorkspaceError, OSError) as error:
                notices.append(f"{card.project_id} 收件箱暂不可读：{error}")
                continue
            for item in queue.get("items", ()):
                if item.get("status") != "PROPOSED":
                    continue
                item_id = str(item.get("item_id", ""))
                ticket_hash = str(item.get("ticket_hash", ""))
                disposition = str(item.get("disposition", ""))
                attention.append(
                    {
                        "priority": 3,
                        "kind": "confirm_triage",
                        "label": _KIND_LABELS["confirm_triage"],
                        "project_id": card.project_id,
                        "project_name": card.project_name,
                        "item_id": item_id,
                        "ticket_hash": ticket_hash,
                        "title": str(item.get("original_words") or item.get("title") or item_id),
                        "detail": str(item.get("reason", "")),
                        "route": str(item.get("route", "")),
                        "actionable": disposition != "REJECT",
                        "blocked_reason": "分诊建议退回，可核对后驳回" if disposition == "REJECT" else "",
                        "command": (
                            f"auto-pm -w {workspace_arg} pm inbox confirm {item_id}"
                            f" --ticket-hash {ticket_hash}"
                        ),
                    }
                )
            for note in queue.get("notes", ()):
                note_id = str(note.get("note_id", ""))
                attention.append(
                    {
                        "priority": 4,
                        "kind": "raw_note",
                        "label": _KIND_LABELS["raw_note"],
                        "project_id": card.project_id,
                        "project_name": card.project_name,
                        "note_id": note_id,
                        "title": str(note.get("title") or note.get("original_words") or note_id),
                        "detail": str(note.get("original_words", "")),
                        "actionable": True,
                        "blocked_reason": "",
                        "command": (
                            f"auto-pm -w {workspace_arg} pm inbox list"
                            f" --project-id {card.project_id} --notes-only"
                        ),
                    }
                )

        # 4. Approved manual/desk missions waiting to be focused, plus currently active work.
        for board in snapshot.boards:
            if board.project_id not in allowed_ids:
                continue
            for running in board.active:
                active.append(
                    {
                        "project_id": board.project_id,
                        "project_name": board.project_name,
                        "mission_id": running.mission_id,
                        "title": running.title,
                        "state_label": running.state_label,
                        "note": running.note,
                        "providers": list(board.desk_providers.get(running.mission_id, ())),
                    }
                )
            for waiting in board.waiting:
                if not waiting.can_focus:
                    continue
                providers = list(board.desk_providers.get(waiting.mission_id, ()))
                attention.append(
                    {
                        "priority": 5,
                        "kind": "focus_mission",
                        "label": _KIND_LABELS["focus_mission"],
                        "project_id": board.project_id,
                        "project_name": board.project_name,
                        "mission_id": waiting.mission_id,
                        "title": waiting.title,
                        "detail": waiting.note or waiting.state_label,
                        "providers": providers,
                        "actionable": True,
                        "blocked_reason": "",
                        "command": (
                            f"auto-pm -w {workspace_arg} pm switch --pid {board.project_id}"
                            f' --to {waiting.mission_id} --reason "选定当前任务" --summary "切换前状态已核对"'
                        ),
                    }
                )

        counts = {
            "accept": sum(1 for row in attention if row["kind"] == "accept"),
            "approve_scope": sum(1 for row in attention if row["kind"] == "approve_scope"),
            "confirm_triage": sum(1 for row in attention if row["kind"] == "confirm_triage"),
            "raw_note": sum(1 for row in attention if row["kind"] == "raw_note"),
            "focus_mission": sum(1 for row in attention if row["kind"] == "focus_mission"),
            "active": len(active),
            "total_attention": len(attention),
        }
        return {
            "schema_version": "pm-today.v1",
            "workspace_root": str(self._workspace_root),
            "project_ids": [card.project_id for card in projects],
            "needs_studio_open": needs_studio_open,
            "next_command": f"auto-pm -w {workspace_arg} studio open" if needs_studio_open else (
                attention[0]["command"] if attention else ""
            ),
            "counts": counts,
            "top_action": attention[0] if attention else None,
            "attention": attention,
            "active": active,
            "notices": list(dict.fromkeys(notices)),
        }


def format_boss_today_text(report: dict[str, Any]) -> str:
    """Render a concise, human-first Chinese summary of what needs the boss right now."""
    lines: list[str] = []
    if report.get("needs_studio_open"):
        lines.append("当前目录尚未绑定驾驶舱工作区。")
        lines.append(f"下一步：{report.get('next_command', '')}")
        for notice in report.get("notices", ()):
            lines.append(f"提示：{notice}")
        return "\n".join(lines)

    counts = report["counts"]
    project_ids = report.get("project_ids", ())
    lines.append(f"今日驾驶舱概览（工程：{', '.join(project_ids)}）")
    lines.append(
        "要你出手："
        f"待验收 {counts['accept']} · 待批范围 {counts['approve_scope']} · "
        f"待确分诊 {counts['confirm_triage']} · 待整理原话 {counts['raw_note']} · "
        f"待选当前任务 {counts['focus_mission']} ｜ 当前在干 {counts['active']}"
    )

    top = report.get("top_action")
    if top is None:
        lines.append("现在没有要你出手的事。")
    else:
        lines.append("")
        lines.append(f"现在最该你办的一件：[{top['label']}] {top['project_id']} · {top['title']}")
        if top.get("blocked_reason"):
            lines.append(f"  说明：{top['blocked_reason']}")
        lines.append(f"  命令：{top['command']}")
        remaining = report.get("attention", ())[1:]
        if remaining:
            lines.append("")
            lines.append(f"其余待办（{len(remaining)} 件）：")
            for idx, item in enumerate(remaining, start=2):
                lines.append(f"  {idx}. [{item['label']}] {item['project_id']} · {item['title']}")

    active = report.get("active", ())
    if active:
        lines.append("")
        lines.append("当前在干：")
        for row in active:
            providers = "、".join(row.get("providers", ()))
            suffix = f"（主办：{providers}）" if providers else ""
            lines.append(f"  - {row['project_id']} · {row['title']} [{row['state_label']}]{suffix}")

    for notice in report.get("notices", ()):
        lines.append(f"提示：{notice}")
    return "\n".join(lines)
