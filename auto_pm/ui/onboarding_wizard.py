"""Read-only main-window onboarding summary and report projections.

Reuses ``AgentOnboardService``, ``onboard_summary.checked_guidance``, and
``onboard_report.render_report`` as the single source of truth so the main
cockpit displays the same read-only facts as ``auto-pm agent onboard`` without
writing files, touching Git, or requiring GitHub.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from auto_pm.application.core.agent_onboard_service import AgentOnboardError, AgentOnboardService
from auto_pm.application.core.project_center import (
    HAS_COMMIT,
    NO_COMMIT,
    NO_GIT,
    baseline_status,
)
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.application.core.project_specification import specification_summary
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.ui.cli.onboard_report import render_report, unavailable_report
from auto_pm.ui.cli.onboard_summary import _PROJECT_SOURCES, checked_guidance

_READ_BOUNDARY_NOTE = "只读体检 · 不改工程文件、不建 Git、不要求连 GitHub、不授权 Agent 开工"
_APPROVAL_LABELS = {
    "PIN_REQUIRED": "本人批准口令已就绪",
    "LEGACY_CONFIRMATION": "沿用原确认方式",
    "BLOCKED": "本人批准设置待补齐",
}
_BASELINE_GUIDANCE = {
    NO_GIT: "可查看报告、澄清需求和准备草稿。暂不能开隔离工位。独立个人工程可在工程中心另行确认转为受管 Git 工程。",
    NO_COMMIT: "暂不能开隔离工位。请本人在本地 Git 工具中逐项核对文件和暂存区，排除敏感及无关文件后单独确认首次提交。",
    HAS_COMMIT: "执行仍须满足原工单、审批和工位条件。",
}
_IDENTITY_CHECK_IDS = frozenset({"project_binding", "control_root_identity", "ledger_and_orders"})


def _is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def read_business_number(
    workspace_root: Path, project_root: Path, project_id: str, *, is_team: bool
) -> str:
    """Read ONLY an explicitly declared business number; never infer from folder/project names."""
    if is_team:
        return project_id
    try:
        folder = require_safe_workspace_path(workspace_root, project_root, label="工程目录")

        # 1. Explicit project_id in .copier-answers.yml (never fall back to dirname extraction).
        answers_path = require_safe_workspace_path(
            folder, folder / ProjectScanner.COPIER_ANSWERS_FILE, label="工程元数据"
        )
        if _is_regular_file(answers_path):
            raw_answers = yaml.safe_load(answers_path.read_text(encoding="utf-8"))
            if isinstance(raw_answers, dict):
                explicit_id = raw_answers.get("project_id")
                if isinstance(explicit_id, str) and explicit_id.strip():
                    return " ".join(explicit_id.split())
            return ""

        # 2. Explicit project_id in .plc.json (never fall back to project name or folder basename).
        plc_path = require_safe_workspace_path(
            folder, folder / ProjectScanner.PLC_JSON_FILE, label="工程元数据"
        )
        if _is_regular_file(plc_path):
            raw_plc = json.loads(plc_path.read_text(encoding="utf-8"))
            if isinstance(raw_plc, dict):
                explicit_id = raw_plc.get("project_id")
                if isinstance(explicit_id, str) and explicit_id.strip():
                    return " ".join(explicit_id.split())
            return ""

        # 3. Single unambiguous PM_SESSION_<BUSINESS_ID>.md anchor matching formal ID pattern.
        anchors = [
            entry
            for entry in sorted(os.listdir(folder))
            if ProjectScanner.is_pm_session_anchor(entry) and _is_regular_file(folder / entry)
        ]
        if len(anchors) == 1:
            candidate = anchors[0][len(ProjectScanner.PM_SESSION_PREFIX) : -len(".md")].strip()
            if ProjectScanner._PROJECT_ID_RE.fullmatch(candidate):
                return candidate
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return ""
    return ""


def _resolve_baseline_state(control_root: Path, report: dict[str, Any]) -> str:
    """Reuse the onboard Git check result on the same control root to avoid duplicate Git calls."""
    if not os.path.lexists(control_root / ".git"):
        return NO_GIT
    checks_by_id = {item["id"]: item for item in report.get("checks", ())}
    git_check = checks_by_id.get("git_isolation_readiness")
    if isinstance(git_check, dict):
        status = git_check.get("status")
        summary = str(git_check.get("summary") or "")
        if status == "pass":
            return HAS_COMMIT
        if "尚无首次提交" in summary:
            return NO_COMMIT
    return baseline_status(control_root)


def baseline_notice(control_root: Path, report: dict[str, Any]) -> tuple[str, str]:
    """Match Project Center's read-only baseline guidance without mutating Git."""
    state = _resolve_baseline_state(control_root, report)
    guidance = _BASELINE_GUIDANCE.get(state, "请先核对原控制根与 Git 状态，暂不进入施工。")
    if state != HAS_COMMIT and report["project"]["has_git"]:
        guidance += "  §5 的 Git 检查仅表示检测到仓库标记。"
    return state, f"原控制根 · {state}。{guidance}  查看报告不授权 Agent 开工。"


def read_verified_onboarding(
    project_id: str,
    *,
    workspace_root: Path,
    control_root: Path,
    read_handoff: Callable[[str], dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one verified, single-project read-only onboarding inspection."""
    pid = project_id.strip()
    if not pid:
        raise AgentOnboardError("请先在驾驶舱中选择一个已登记工程。")
    handoff = read_handoff(pid)
    expected_identity = str(handoff["binding_identity"])
    command = handoff.get("command") or []
    team_handoff = "--team-handoff" in command
    personal_handoff = "--personal-handoff" in command
    report = AgentOnboardService(
        workspace_root,
        control_root=control_root,
    ).onboard(
        project_id=pid,
        expect_identity=expected_identity,
        personal_handoff=personal_handoff,
        team_handoff=team_handoff,
    )
    project = report["project"]
    boundary = report["read_boundary"]
    if (
        report.get("read_only") is not True
        or boundary.get("workspace_and_ledger_mutated") is not False
        or project.get("project_id") != pid
        or project.get("binding_identity") != expected_identity
        or Path(str(project.get("project_root", ""))) != Path(str(handoff["project_root"]))
    ):
        raise AgentOnboardError("当前工程与体检报告身份不符，未核验。")
    return handoff, report


def _open_counts_text(report: dict[str, Any], *, identity_conflict: bool) -> str:
    if identity_conflict:
        return "账本状态未核验"
    if report.get("zero_orders") is True:
        return "当前工程零工单"
    pointers = report["resume_pointers"]
    parts = [
        f"{label} {len(pointers[key])}"
        for key, label in (
            ("open_notes", "待整理原话"),
            ("open_triage_items", "待分诊"),
            ("pending_scope_cards", "待批范围卡"),
            ("missions", "在办/待核对工单"),
        )
        if pointers.get(key)
    ]
    return " · ".join(parts) if parts else "账本状态待核对"


def _git_chip(baseline_state: str, report: dict[str, Any], check: dict[str, str]) -> str:
    if baseline_state == HAS_COMMIT and check["status"] == "pass":
        return "已有 Git 基线提交"
    if baseline_state == NO_COMMIT:
        return "已有 Git · 尚无首次提交"
    if baseline_state == NO_GIT and not report["project"]["has_git"]:
        return "无本地 Git（普通目录）"
    return "Git 状态待核对"


def build_onboarding_summary(
    project_id: str,
    *,
    workspace_root: Path,
    control_root: Path,
    read_handoff: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Return a compact, CLI-aligned read-only summary for the main cockpit card."""
    try:
        _, report = read_verified_onboarding(
            project_id,
            workspace_root=workspace_root,
            control_root=control_root,
            read_handoff=read_handoff,
        )
        project = report["project"]
        checks = report["checks"]
        checks_by_id = {item["id"]: item for item in checks}
        blocked_items = [
            f"{item['label']}：{item['summary']}"
            for item in checks
            if item["status"] == "blocked"
        ]
        blocked_items.extend(f"身份冲突：{reason}" for reason in report["conflicts"])
        warning_items = [
            f"{item['label']}：{item['summary']}"
            for item in checks
            if item["status"] == "warn"
        ]
        warning_labels = [item["label"] for item in checks if item["status"] == "warn"]

        handoff_summary, next_step = checked_guidance(
            report, bool(blocked_items), blocked_hint="先核对上方阻断项。"
        )
        identity_conflict = bool(
            report["conflicts"]
            or report.get("stage") == "conflict"
            or report.get("next_action") == "RESOLVE_CONFLICTS"
            or report["read_boundary"].get("mode") == "unreadable"
            or handoff_summary == "无法核验"
            or any(
                item["id"] in _IDENTITY_CHECK_IDS and item["status"] == "blocked"
                for item in checks
            )
        )
        is_team = project["source"] != "personal-workspace"
        business_id = read_business_number(
            workspace_root,
            Path(str(project["project_root"])),
            str(project["project_id"]),
            is_team=is_team,
        )
        registration_id = "" if is_team else str(project["project_id"])
        name = str(project["name"])
        if is_team:
            identity_line = (
                f"{name} · 业务编号 {business_id}"
                if business_id and business_id.casefold() != name.casefold()
                else f"{name}（{project['project_id']}）"
            )
        elif business_id:
            identity_line = f"{name} · 业务编号 {business_id} · 登记编号 {registration_id}"
        else:
            identity_line = f"{name} · 无业务编号 · 登记编号 {registration_id}"

        state, notice = baseline_notice(control_root, report)
        git_check = checks_by_id["git_isolation_readiness"]
        spec_check = checks_by_id["spec_vault"]
        approval_check = checks_by_id["approval_proof"]
        spec_data = report["specifications"]
        spec_summary = specification_summary(spec_data)
        spec_missing = [str(item) for item in (spec_data.get("missing") or [])]
        if spec_missing and "缺项" not in spec_summary:
            spec_status = f"{spec_summary}（缺项：{'、'.join(spec_missing)}）"
        else:
            spec_status = spec_summary

        counts = Counter(item["status"] for item in checks)
        warning_summary = (
            f"提醒：{'、'.join(warning_labels)}（详见「查看只读体检报告」）"
            if warning_labels
            else ""
        )
        return {
            "ok": not identity_conflict,
            "read_only": True,
            "project_id": str(project["project_id"]),
            "project_name": name,
            "business_id": business_id,
            "registration_id": registration_id,
            "identity_line": identity_line,
            "source": str(project["source"]),
            "source_label": _PROJECT_SOURCES.get(project["source"], str(project["source"])),
            "stack": str(project["stack"]),
            "business_type": str(project.get("business_type") or ""),
            "is_personal_root": (not is_team) and str(project.get("relative_root") or "") == ".",
            "stage": str(report["stage"]),
            "next_action": str(report["next_action"]),
            "zero_orders": None if identity_conflict else report["zero_orders"],
            "handoff_summary": handoff_summary,
            "next_step": next_step,
            "open_counts_text": _open_counts_text(report, identity_conflict=identity_conflict),
            "baseline_state": state,
            "git_status": _git_chip(state, report, git_check),
            "git_tone": git_check["status"],
            "git_detail": git_check["summary"],
            "spec_status": spec_status,
            "spec_tone": spec_check["status"],
            "spec_missing": spec_missing,
            "approval_status": _APPROVAL_LABELS.get(
                str(project.get("approval_readiness", "")), "批准状态未核验"
            ),
            "approval_tone": approval_check["status"],
            "approval_detail": approval_check["summary"],
            "blocked_items": blocked_items,
            "warning_items": warning_items,
            "warning_summary": warning_summary,
            "counts": {
                "pass": counts["pass"],
                "blocked": counts["blocked"],
                "warn": counts["warn"],
                "unchecked": counts["unchecked"],
            },
            "report_notice": notice,
            "read_boundary_note": _READ_BOUNDARY_NOTE,
            "problem": "；".join(blocked_items) if identity_conflict else "",
        }
    except AgentOnboardError as error:
        problem = str(error) or "当前工程身份或原账本未核验，请前往工程中心重新核对。"
    except (OSError, RuntimeError, ValueError, sqlite3.Error, KeyError, TypeError):
        problem = "当前工程身份或原账本未核验，请前往工程中心重新核对。"
    return unverified_onboarding_summary(project_id, problem)


def unverified_onboarding_summary(project_id: str, problem: str) -> dict[str, Any]:
    """Build a fail-closed read-only summary when identity or ledger cannot be verified."""
    return {
        "ok": False,
        "read_only": True,
        "project_id": project_id.strip(),
        "project_name": "",
        "business_id": "",
        "registration_id": "",
        "identity_line": "",
        "source": "",
        "source_label": "",
        "stack": "",
        "business_type": "",
        "is_personal_root": False,
        "stage": "unverified",
        "next_action": "RESOLVE_CONFLICTS",
        "zero_orders": None,
        "handoff_summary": "无法核验",
        "next_step": "停在原工程，前往工程中心核对原登记与账本。",
        "open_counts_text": "账本状态未核验",
        "baseline_state": "",
        "git_status": "Git 状态未核验",
        "git_tone": "blocked",
        "git_detail": "",
        "spec_status": "规范状态未核验",
        "spec_tone": "unchecked",
        "spec_missing": [],
        "approval_status": "批准状态未核验",
        "approval_tone": "unchecked",
        "approval_detail": "",
        "blocked_items": [problem],
        "warning_items": [],
        "warning_summary": "",
        "counts": {"pass": 0, "blocked": 1, "warn": 0, "unchecked": 0},
        "report_notice": "请在原工程重新核验。查看报告不授权 Agent 开工。",
        "read_boundary_note": _READ_BOUNDARY_NOTE,
        "problem": problem,
    }


def unverified_onboarding_report(project_id: str, reason: str) -> dict[str, Any]:
    """Build a fail-closed read-only Markdown report payload."""
    return {
        "ok": False,
        "read_only": True,
        "project_id": project_id.strip(),
        "title": "只读体检报告 · 未核验",
        "notice": f"{reason}，请在原工程或工程中心重新核对。查看报告不授权 Agent 开工。",
        "markdown": unavailable_report(reason),
    }


def build_onboarding_report(
    project_id: str,
    *,
    workspace_root: Path,
    control_root: Path,
    read_handoff: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Return the exact read-only Markdown onboarding report for the main window."""
    try:
        _, report = read_verified_onboarding(
            project_id,
            workspace_root=workspace_root,
            control_root=control_root,
            read_handoff=read_handoff,
        )
        project = report["project"]
        _, notice = baseline_notice(control_root, report)
        return {
            "ok": True,
            "read_only": True,
            "project_id": str(project["project_id"]),
            "title": f"只读体检报告 · {project['name']}（{project['project_id']}）",
            "notice": notice,
            "markdown": render_report(report),
        }
    except (AgentOnboardError, OSError, RuntimeError, ValueError, sqlite3.Error, KeyError, TypeError):
        return unverified_onboarding_report(project_id, "当前工程身份或原账本无法核验")
