"""Read-only daily boss briefing projecting the exact decisions waiting on the user."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.personal_project import REGISTRY, require_not_deleted_team_registry
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_intake_service import PmIntakeError
from auto_pm.application.core.pm_triage_service import PmTriageError
from auto_pm.contracts.pm_cockpit import PmCockpitSnapshot
from auto_pm.infrastructure.continuity_store import ContinuityStoreError
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError, personal_state_root

_KIND_LABELS = {
    "accept": "待你验收",
    "approve_scope": "待你批范围",
    "confirm_triage": "待你确分诊",
    "raw_note": "待整理原话",
    "focus_mission": "待选当前任务",
}
_MISSING_REGISTRY_NOTICE = "工作空间项目清单不存在，驾驶舱已保持只读并停止加载。"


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

    def _cli_prefix(self) -> str:
        base = f'auto-pm -w "{self._workspace_root}"'
        if self._control_root != self._workspace_root:
            return f'{base} --control-root "{self._control_root}"'
        return base

    def _classify_empty_workspace(self, notices: list[str]) -> tuple[bool, str]:
        """Distinguish a genuinely unopened folder from a damaged or deleted registration."""
        registry_present = os.path.lexists(self._control_root / REGISTRY)
        try:
            personal_bound = personal_state_root(self._control_root) is not None
            require_not_deleted_team_registry(self._control_root)
        except PersonalWorkspaceError as error:
            return False, str(error)

        if registry_present or personal_bound:
            detail = notices[0] if notices else "工作区项目登记无法正常读取，驾驶舱已保持只读。"
            return False, detail

        non_missing = [notice for notice in notices if notice != _MISSING_REGISTRY_NOTICE]
        if non_missing:
            return False, non_missing[0]

        if self._control_root != self._workspace_root:
            return False, "所选控制根未绑定工作区，请先核对 --control-root 或在原工程目录执行 studio open。"
        return True, ""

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
        needs_studio_open = False
        workspace_error = ""
        if not projects and not selected:
            needs_studio_open, workspace_error = self._classify_empty_workspace(notices)

        prefix = self._cli_prefix()
        attention: list[dict[str, Any]] = []
        active: list[dict[str, Any]] = []

        # 1. Final user acceptance: enumerate EVERY ACCEPTANCE_PENDING mission across all boards
        # so an active mission A never masks a pending-acceptance mission B (and multiple pending
        # acceptances in the same project are never collapsed into one).
        for board in snapshot.boards:
            if board.project_id not in allowed_ids:
                continue
            for waiting in board.waiting:
                if not waiting.acceptance_pending:
                    continue
                attention.append(
                    {
                        "priority": 1,
                        "kind": "accept",
                        "label": _KIND_LABELS["accept"],
                        "project_id": board.project_id,
                        "project_name": board.project_name,
                        "mission_id": waiting.mission_id,
                        "title": waiting.title,
                        "detail": waiting.note or waiting.state_label,
                        "pin_required": waiting.acceptance_pin_required,
                        "actionable": waiting.can_accept,
                        "blocked_reason": "" if waiting.can_accept else (waiting.note or waiting.state_label),
                        "command": (
                            f"{prefix} pm accept --mission-id {waiting.mission_id}"
                            if waiting.can_accept
                            else f"{prefix} pm missions --pid {board.project_id}"
                        ),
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
                        f"{prefix} pm approve --request-id {pending.request_id} --plan-hash {pending.plan_hash}"
                        if pending.can_approve
                        else f"{prefix} pm pending --project-id {pending.project_id}"
                    ),
                }
            )

        # 3. Inbox triage proposals and raw notes waiting on confirmation or triage.
        triage = DailyTriageService(self._control_root, workspace_root=self._workspace_root)
        for card in projects:
            try:
                queue = triage.queue(card.project_id)
            except (
                PmIntakeError,
                PmTriageError,
                ContinuityStoreError,
                PersonalWorkspaceError,
                OSError,
            ) as error:
                notices.append(f"{card.project_id} 收件箱暂不可读：{error}")
                continue
            for item in queue.get("items", ()):
                if item.get("status") != "PROPOSED":
                    continue
                item_id = str(item.get("item_id", ""))
                ticket_hash = str(item.get("ticket_hash", ""))
                disposition = str(item.get("disposition", ""))
                is_reject = disposition == "REJECT"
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
                        "disposition": disposition,
                        "actionable": not is_reject,
                        "blocked_reason": "分诊建议退回，请先查看原分诊单后再决定是否驳回" if is_reject else "",
                        "command": (
                            f"{prefix} pm inbox show {item_id}"
                            if is_reject
                            else f"{prefix} pm inbox confirm {item_id} --ticket-hash {ticket_hash}"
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
                        "command": f"{prefix} pm inbox list --project-id {card.project_id} --notes-only",
                    }
                )

        # 4. Approved manual/desk missions waiting to be focused, plus currently active work.
        # Provide only a read-only orientation command here so a stale briefing can never
        # silently park a later-focused Mission with a pre-filled checkpoint summary.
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
                        "detail": (
                            f"{waiting.note or waiting.state_label}；"
                            "请先核对当前焦点任务，再在驾驶舱切换或在终端填写真实断点执行切换"
                        ),
                        "providers": providers,
                        "actionable": True,
                        "blocked_reason": "",
                        "command": f"{prefix} pm missions --pid {board.project_id}",
                    }
                )

        # Prefer actionable decisions ahead of blocked/reject-only items while keeping priority order.
        ordered_attention = sorted(
            attention,
            key=lambda row: (0 if row["actionable"] else 1, row["priority"]),
        )

        counts = {
            "accept": sum(1 for row in ordered_attention if row["kind"] == "accept"),
            "approve_scope": sum(1 for row in ordered_attention if row["kind"] == "approve_scope"),
            "confirm_triage": sum(1 for row in ordered_attention if row["kind"] == "confirm_triage"),
            "raw_note": sum(1 for row in ordered_attention if row["kind"] == "raw_note"),
            "focus_mission": sum(1 for row in ordered_attention if row["kind"] == "focus_mission"),
            "active": len(active),
            "total_attention": len(ordered_attention),
        }
        next_command = ""
        if needs_studio_open:
            next_command = f"{prefix} studio open"
        elif not workspace_error and ordered_attention:
            next_command = str(ordered_attention[0]["command"])

        return {
            "schema_version": "pm-today.v1",
            "workspace_root": str(self._workspace_root),
            "control_root": str(self._control_root),
            "project_ids": [card.project_id for card in projects],
            "needs_studio_open": needs_studio_open,
            "workspace_error": workspace_error,
            "next_command": next_command,
            "counts": counts,
            "top_action": ordered_attention[0] if ordered_attention else None,
            "attention": ordered_attention,
            "active": active,
            "notices": list(dict.fromkeys(notices)),
        }


def format_boss_today_text(report: dict[str, Any]) -> str:
    """Render a concise, human-first Chinese summary of what needs the boss right now."""
    lines: list[str] = []
    if report.get("workspace_error"):
        lines.append(f"工作区登记异常，驾驶舱保持只读未修改现场：{report['workspace_error']}")
        for notice in report.get("notices", ()):
            if notice != report["workspace_error"]:
                lines.append(f"提示：{notice}")
        return "\n".join(lines)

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
