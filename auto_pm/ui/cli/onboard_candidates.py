"""Read-only cross-check of the two Mission projections in an onboard result."""

from __future__ import annotations

from typing import Any

_CONFIRM = "CONFIRM_ORIGINAL_MISSION"
_REVIEW = "REVIEW_HANDOFF_EVIDENCE"
_GROUPS = {
    "active_missions": {"ACTIVE"},
    "parked_missions": {"PARKED"},
    "waiting_missions": {"DRAFT", "AWAITING_APPROVAL", "BLOCKED"},
    "acceptance_pending_missions": {"ACCEPTANCE_PENDING"},
}
# Exactly the common projection in AgentOnboardService. Neither side supplies a Work ID.
_TEXT = (
    "mission_id",
    "request_id",
    "change_id",
    "state",
    "run_id",
    "checkpoint_id",
    "checkpoint_summary",
    "specification_verification",
    "workstation_path",
    "workstation_owner",
    "workstation_status",
    "resume_action",
)
_LISTS = ("approved_specifications", "scope_paths", "declared_dirty_paths", "acceptance_criteria")
_REFS = {
    "request_id": "原请求",
    "run_id": "Run",
    "checkpoint_id": "断点",
    "checkpoint_summary": "断点摘要",
}
REVIEW_HINT = (
    "停止续办，仅读取原单。请负责人核对原工程、请求、Mission 和原批准范围。"
    "原 Work 编号未提供，须回原单核对 Work、Run、断点和未完步骤。"
    "不按更新时间选择主线，不新建同名单。本次体检不授予执行权限。"
)


class CandidateMismatchError(ValueError):
    """No partial candidate list should survive a projection mismatch."""

    def __init__(self) -> None:
        super().__init__(
            "原单与续办指针缺失、重复或矛盾，原断点无法核验，停止续办，请负责人只核对原单"
        )


def _review_label(row: dict[str, Any]) -> str:
    label = "当前候选" if row["state"] == "ACTIVE" else "搁置候选"
    missing = [name for key, name in _REFS.items() if not row[key].strip()]
    if row["resume_action"] == _REVIEW:
        missing.append("原审批或工位")
    if row["specification_verification"] != "verified" or not row["approved_specifications"]:
        missing.append("原卡规范")
    return label + (" · 交接证据不全，待核对" + "、".join(missing) if missing else "")


def check_summary(report: dict[str, Any], check: dict[str, Any]) -> str:
    """Keep check facts, but suppress the service's embedded choice prompt in a conflict."""
    summary: str = check["summary"]
    if report["conflicts"] and check["id"] == "ledger_and_orders":
        return summary.replace("；请本人确认具体原单", "")
    return summary


def show_mission_action(report: dict[str, Any], row: dict[str, Any]) -> bool:
    """In a conflict, retain evidence warnings but never recommend an action."""
    action: str = row["resume_action"]
    return not report["conflicts"] or action == _REVIEW


def candidate_labels(report: dict[str, Any]) -> dict[str, str]:
    """Match by identity, never by position, timestamp or title. Only for the CLI views."""
    try:
        orders = report["orders"]
        pointers = report["resume_pointers"]["missions"]
        count = len(orders["active_missions"]) + len(orders["parked_missions"])
        confirm = report["next_action"] == _CONFIRM
        # Only a report without a candidate on either side may skip reconciliation.
        # A single match keeps the original guidance, including its session checks.
        if (
            not confirm
            and not count
            and not any(
                p["state"] in {"ACTIVE", "PARKED"} or p["resume_action"] == _CONFIRM
                for p in pointers
            )
        ):
            return {}
        # The service assigns row actions before a control-root conflict takes
        # precedence over the global action. Still validate both projections.
        multi = count > 1
        conflicts = report["conflicts"]
        if conflicts or report["stage"] == "conflict" or report["next_action"] == "RESOLVE_CONFLICTS":
            boundary = report["read_boundary"]
            controls = [c for c in report["checks"] if c["id"] == "control_root_identity"]
            if (
                report["stage"] != "conflict"
                or report["next_action"] != "RESOLVE_CONFLICTS"
                or not isinstance(conflicts, list)
                or not conflicts
                or any(not isinstance(reason, str) or not reason.strip() for reason in conflicts)
                or len(controls) != 1
                or controls[0]["status"] != "blocked"
                or not controls[0]["summary"].strip()
                or orders["zero_orders"] is not False
                or report["handoff_source"] != "ledger"
                or boundary["ledger_present"] is not True
                or boundary["workspace_and_ledger_mutated"] is not False
                or boundary["ephemeral_temp_snapshot_cleaned"] is not True
            ):
                raise CandidateMismatchError()
        elif confirm != multi or (multi and report["stage"] != "handoff_review"):
            raise CandidateMismatchError()
        if (
            report["zero_orders"] is not False
            or report["read_boundary"]["mode"] != "ephemeral_temp_snapshot_cleaned"
        ):
            raise CandidateMismatchError()

        originals: dict[str, dict[str, Any]] = {}
        for group, states in _GROUPS.items():
            if not isinstance(orders[group], list):
                raise CandidateMismatchError()
            for original in orders[group]:
                key = original["mission_id"]
                if not key.strip() or key in originals or original["state"] not in states:
                    raise CandidateMismatchError()
                originals[key] = original

        labels: dict[str, str] = {}
        seen: set[tuple[str, str]] = set()
        for row in pointers:
            key = row["mission_id"]
            original = originals.pop(key)
            if any(not isinstance(row[k], str) or original[k] != row[k] for k in _TEXT):
                raise CandidateMismatchError()
            if any(not isinstance(row[k], list) or original[k] != row[k] for k in _LISTS):
                raise CandidateMismatchError()
            for field in ("mission_id", "request_id", "run_id", "checkpoint_id"):
                value = row[field]
                if value:
                    if value != value.strip() or not value.isprintable() or (field, value) in seen:
                        raise CandidateMismatchError()
                    seen.add((field, value))
            if multi and row["state"] in {"ACTIVE", "PARKED"}:
                if row["resume_action"] not in {_CONFIRM, _REVIEW} or row["workstation_path"]:
                    raise CandidateMismatchError()
                labels[key] = _review_label(row)
            elif row["resume_action"] == _CONFIRM:
                raise CandidateMismatchError()
        if originals or (multi and len(labels) != count):
            raise CandidateMismatchError()
        return {} if conflicts else labels
    except (KeyError, AttributeError, TypeError) as error:
        raise CandidateMismatchError() from error
