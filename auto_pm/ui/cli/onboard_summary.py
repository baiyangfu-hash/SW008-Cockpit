"""Human-readable guidance from one existing read-only onboarding report."""

from __future__ import annotations

from typing import Any

from auto_pm.application.core.agent_onboard_service import SCHEMA_VERSION, missing_handoff_evidence
from auto_pm.application.core.first_claim import STACK_REVIEW
from auto_pm.application.core.project_specification import baseline_notes, order_specification_note
from auto_pm.contracts.mission import BOARD_COLUMN_BY_STATE, MissionBoardColumn, MissionState
from auto_pm.ui.cli.onboard_candidates import (
    REVIEW_HINT,
    candidate_labels,
    check_summary,
    show_mission_action,
)

_MISSION_STATES = {state.value for state in MissionState}

_CHECK_LABELS = {
    "blocked": "阻断",
    "warn": "提醒",
    "unchecked": "未核验",
    "not_applicable": "不适用",
}
_PROJECT_SOURCES = {
    "personal-workspace": "个人登记",
    "copier": "团队名册 · 模板元数据",
    "plc_json": "团队名册 · PLC 元数据",
    "pm_session": "团队名册 · 项目记录",
}
_ACTIONS = {
    "RESOLVE_CONFLICTS": ("conflict", "核对原登记与账本后再进行只读体检。"),
    "CONFIRM_ORIGINAL_MISSION": ("handoff_review", "请本人从候选中确认要核对的原工单。"),
    "REVIEW_HANDOFF_EVIDENCE": ("handoff_review", "请负责人核对原审批和工位证据，核清前停在原单。"),
    "REVIEW_ORDER_SPECIFICATIONS": ("active_execution", "核对原范围卡绑定的规范和版本。"),
    "REVIEW_EXECUTION_STACK": ("handoff_review", STACK_REVIEW),
    "REVERIFY_SUBMISSION": ("acceptance_pending", "对照原工单复核交件证据。"),
    "AWAIT_HUMAN_ACCEPTANCE": ("acceptance_pending", "等本人核对原交件并签收。"),
    "CLAIM_ORDER": ("mission_waiting", "只读核对原工单和领单条件。"),
    "RETRY_ORIGINAL_CLAIM": ("active_execution", "核对原工单的领单条件。"),
    "RESUME_ACTIVE_MISSION": ("active_execution", "先只读核对原工单和最近断点。"),
    "REVIEW_RESUME_CONDITIONS": ("active_execution", "先只读核对原工单和最近断点。"),
    "AWAIT_SCOPE_APPROVAL": ("scope_review", "等本人核对并批准原范围卡。"),
    "REVIEW_WAITING_MISSION": ("mission_waiting", "核对原工单的等待原因。"),
    "CLARIFY_OR_PREPARE_SCOPE": ("clarification", "请确认原需求及可核验的验收条件。"),
    "RESUME_OR_NEW_REQUIREMENT": ("parked", "请本人决定核对原断点还是另提需求。"),
    "AWAIT_REQUIREMENT": ("zero_order", "等负责人提出需求。"),
}
_MISSION_ACTIONS = {
    "COMPLETED",
    "AWAIT_HUMAN_ACCEPTANCE",
    "REVERIFY_SUBMISSION",
    "FIX_AND_RESUBMIT",
    "RESUME_WORKSTATION",
    "RETRY_CLAIM",
    "CLAIM_ORDER",
    "AWAIT_FOCUS",
    "RESUME_PARKED",
    "REVIEW_BLOCKED",
    "REVIEW_HANDOFF_EVIDENCE",
    "REVIEW_ORDER_SPECIFICATIONS",
    "REVIEW_EXECUTION_STACK",
    "CONFIRM_ORIGINAL_MISSION",
}
_PENDING_STAGES = {
    "clarification": "待澄清或分诊",
    "scope_review": "待审批",
    "mission_waiting": "原工单等待中",
    "active_execution": "原工单进行中",
    "parked": "原工单已搁置",
    "acceptance_pending": "待复核或签收",
}


def matching_stage(stage: str, action: str) -> bool:
    # Earlier reports used active_execution for an interrupted claim.
    return stage == _ACTIONS[action][0] or (
        stage == "mission_waiting" and action == "RETRY_ORIGINAL_CLAIM"
    )


_READY_HANDOFF = "原工位已准备，待领单（READY）"


def show_station(handoff: str, row: dict[str, Any]) -> bool:
    return handoff == f"交接可核验，原工单 {row['mission_id']}" or (
        handoff == _READY_HANDOFF and row["state"] == "ACTIVE"
    )


def resume_hold(report: dict[str, Any]) -> str:
    """An empty reason requires a positive current-session check, even for older reports."""
    status = report.get("resume_check")
    if any(check["status"] == "blocked" for check in report["checks"]):
        reason = "请先核对体检阻断项。"
    elif status == "VERIFIED" and report["next_action"] == "RESUME_ACTIVE_MISSION":
        return ""
    elif status == "PAUSED":
        reason = "工作室已暂停，请等待负责人恢复营业后重新体检。"
    elif status == "REVIEW_EXPIRED_LEASE":
        reason = "原租约已到期或持有人不符，请负责人核对原 Run 和租约后重新体检。"
    else:
        reason = "请原主办核验工作室状态、当前会话凭据和原租约后重新体检。"
    return f"原单和断点仅供只读找回。{reason}核清前不改文件、不写断点、不交件。"


def _pending_claim(
    report: dict[str, Any], candidates: list[dict[str, Any]], hint: str
) -> tuple[str, str]:
    """Only the service can verify the intent, Run state and original Git station."""
    orders = report["orders"]
    if len(candidates) != 1 or len(orders["active_missions"]) != 1 or orders["parked_missions"]:
        raise ValueError("缺少唯一原工单")
    row = candidates[0]
    original = orders["active_missions"][0]
    for key in ("project_binding", "control_root_identity", "ledger_and_orders"):
        if [c["status"] for c in report["checks"] if c["id"] == key] != ["pass"]:
            raise ValueError("原工程或账本身份未核验")
    if (
        row["state"] != "ACTIVE"
        or any(original[k] != v for k, v in row.items())
        or not all(row[k].strip() for k in ("mission_id", "request_id", "change_id"))
        or row["checkpoint_id"] != ""
        or row["checkpoint_summary"] != ""
    ):
        raise ValueError("原工单与领单证据不一致")

    role = orders["confirmed_intent_role"]
    owner = row["workstation_owner"]
    no_station = (row["run_id"], row["workstation_path"], original["workstation_branch"]) == (
        "",
        "",
        "",
    )
    if report["next_action"] == "CLAIM_ORDER":
        if not (
            row["resume_action"] == "CLAIM_ORDER"
            and row["workstation_status"] == "待领单"
            and role == owner == ""
            and no_station
        ):
            raise ValueError("首领与已有执行证据冲突")
        return "有待办，暂无可接续 Run（原工单待领单）", hint

    if not (
        row["resume_action"] == "RETRY_CLAIM"
        and role.strip()
        and owner.strip()
        and report["role"]["selection_basis"] == "confirmed_execution_intent"
        and report["role"]["role_id"] == role
    ):
        raise ValueError("原工单领单意图无法核验")
    if no_station and row["workstation_status"] == "领单未完成，请沿原单重试领取":
        return "有待办，暂无可接续 Run（原工单领单未完成）", hint
    # The onboard service emits this status only for a READY Run and matching intent.
    # Failed handoff verification overrides it and strips the station path.
    if (
        row["workstation_status"] == "工位已准备，待领单"
        and row["run_id"].strip()
        and row["workstation_path"].strip()
        and original["workstation_branch"].strip()
    ):
        return _READY_HANDOFF, hint
    raise ValueError("原工单与待领工位证据不一致")


def _guidance(
    report: dict[str, Any],
    pointers: dict[str, list[dict[str, Any]]],
) -> tuple[str, str]:
    stage, action = report["stage"], report["next_action"]
    mode = report["read_boundary"]["mode"]
    zero_orders = report["zero_orders"]
    if (
        report["conflicts"]
        or zero_orders is None
        or mode == "unreadable"
        or action == "RESOLVE_CONFLICTS"
    ):
        return "无法核验", _ACTIONS["RESOLVE_CONFLICTS"][1]

    hint = _ACTIONS[action][1]
    has_pointers = any(pointers.values())
    if (
        not matching_stage(stage, action)
        or zero_orders is not (not has_pointers)
        or report["orders"]["zero_orders"] is not zero_orders
        or report["handoff_source"] != "ledger"
        or report["read_boundary"]["workspace_and_ledger_mutated"] is not False
        or report["read_boundary"]["ephemeral_temp_snapshot_cleaned"] is not True
        or (action == "AWAIT_REQUIREMENT") is not zero_orders
        or mode not in {"no_ledger_zero_io", "ephemeral_temp_snapshot_cleaned"}
        or (mode == "no_ledger_zero_io" and has_pointers)
        or report["read_boundary"]["ledger_present"]
        is not (mode == "ephemeral_temp_snapshot_cleaned")
    ):
        raise ValueError("体检阶段、账本边界与待办记录不一致")

    missions = pointers["missions"]
    candidates = [row for row in missions if row["state"] in {"ACTIVE", "PARKED"}]
    if action == "CONFIRM_ORIGINAL_MISSION":
        if len(candidates) < 2:
            raise ValueError("候选数量与下一步不一致")
        return "有多个原工单，待本人确认", hint

    if action == "REVIEW_EXECUTION_STACK":
        if len(candidates) != 1 or candidates[0]["resume_action"] != action or candidates[0]["run_id"]:
            raise ValueError("原工单领单状态与下一步不一致")
        return "原单已找到，执行技术栈待核对", hint
    if action in {"REVIEW_HANDOFF_EVIDENCE", "REVIEW_ORDER_SPECIFICATIONS"}:
        if len(candidates) != 1 or candidates[0]["resume_action"] != action:
            raise ValueError("原工单证据与下一步不一致")
        return "原单已找到，交接无法核验", hint
    if action == "AWAIT_REQUIREMENT":
        return "无交接，当前工程零工单", hint

    if action in {"RESUME_ACTIVE_MISSION", "REVIEW_RESUME_CONDITIONS", "RESUME_OR_NEW_REQUIREMENT"}:
        state = "PARKED" if action == "RESUME_OR_NEW_REQUIREMENT" else "ACTIVE"
        if len(candidates) != 1 or candidates[0]["state"] != state:
            raise ValueError("原工单阶段或候选数量与下一步不一致")
        row = candidates[0]
        awaiting_claim = row["resume_action"] == "CLAIM_ORDER" and state == "ACTIVE"
        if (
            awaiting_claim
            and not row["run_id"]
            and not row["workstation_path"]
            and not row["checkpoint_id"]
        ):
            return "有待办，暂无可接续 Run（原工单待领单）", "只读核对原工单和领单条件。"
        resume_actions = (
            {"RESUME_WORKSTATION", "FIX_AND_RESUBMIT"} if state == "ACTIVE" else {"RESUME_PARKED"}
        )
        if row["resume_action"] == "REVIEW_ORDER_SPECIFICATIONS" and state == "PARKED":
            return "原单已找到，交接无法核验", _ACTIONS["REVIEW_ORDER_SPECIFICATIONS"][1]
        if row["resume_action"] not in resume_actions:
            raise ValueError("原工单续办动作与下一步不一致")
        missing = missing_handoff_evidence(row)
        if missing:
            return "原单已找到，交接无法核验", f"核对原工单缺少的证据（{'、'.join(missing)}）。"
        return f"交接可核验，原工单 {row['mission_id']}", hint

    if stage == "mission_waiting" and action in {"CLAIM_ORDER", "RETRY_ORIGINAL_CLAIM"}:
        return _pending_claim(report, candidates, hint)
    if action == "RETRY_ORIGINAL_CLAIM" and (
        len(candidates) != 1
        or candidates[0]["state"] != "ACTIVE"
        or candidates[0]["resume_action"] != "RETRY_CLAIM"
        or any(candidates[0][key] for key in ("run_id", "workstation_path", "checkpoint_id"))
    ):
        raise ValueError("原工单领单状态与下一步不一致")
    if stage == "clarification" and not (pointers["open_notes"] or pointers["open_triage_items"]):
        raise ValueError("缺少待澄清或分诊的原请求")
    if stage == "scope_review" and not pointers["pending_scope_cards"]:
        raise ValueError("缺少待审批的原范围卡")
    if stage == "mission_waiting" and not any(
        BOARD_COLUMN_BY_STATE[MissionState(row["state"])] is MissionBoardColumn.WAITING
        and row["state"] != "ACCEPTANCE_PENDING"
        for row in missions
    ):
        raise ValueError("缺少等待中的原工单")
    if stage == "acceptance_pending":
        acceptance_actions = {
            row["resume_action"] for row in missions if row["state"] == "ACCEPTANCE_PENDING"
        }
        if action not in acceptance_actions or (
            action == "AWAIT_HUMAN_ACCEPTANCE" and "REVERIFY_SUBMISSION" in acceptance_actions
        ):
            raise ValueError("原交件状态与下一步不一致")

    pending = _PENDING_STAGES[stage]
    if action == "RETRY_ORIGINAL_CLAIM" or not any(row["run_id"] for row in missions):
        return f"有待办，暂无可接续 Run（{pending}）", hint
    return f"有待办（{pending}）", hint


def checked_guidance(
    report: dict[str, Any], blocked: bool, *, blocked_hint: str = "先核对上方阻断项。"
) -> tuple[str, str]:
    """Apply the same evidence and handoff rules to both text formats."""
    pointers = report["resume_pointers"]
    pointer_keys = ("missions", "pending_scope_cards", "open_notes", "open_triage_items")
    if any(not isinstance(pointers[key], list) for key in pointer_keys):
        raise ValueError("续办指针字段无效")
    missions = pointers["missions"]
    if any(
        row["resume_action"] not in _MISSION_ACTIONS or row["state"] not in _MISSION_STATES
        for row in missions
    ):
        raise ValueError("原工单状态或续办枚举未识别")
    if len({row["mission_id"] for row in missions}) != len(missions):
        raise ValueError("同一原工单重复出现")
    handoff, hint = _guidance(report, {key: pointers[key] for key in pointer_keys})
    if blocked and handoff not in {"无法核验", "原单已找到，交接无法核验"}:
        hint = blocked_hint
    return handoff, hint


def render_onboard_text(report: dict[str, Any]) -> str:
    """Summarize without inferring an empty ledger from a refused or incomplete report."""
    lines: list[str] = []
    try:
        if report["schema_version"] != SCHEMA_VERSION or report["read_only"] is not True:
            raise ValueError("体检报告版本或只读标记未识别")
        project = report["project"]
        source = _PROJECT_SOURCES.get(project["source"])
        if not source or not all(
            isinstance(project.get(key), str) and project[key].strip()
            for key in ("project_id", "name", "binding_identity")
        ):
            raise ValueError("工程身份或登记来源不明")
        lines.append(
            f"项目：{project['project_id']}（{project['name']}） · {source} · 技术栈 {project['stack']}"
            + (f" · 业务类型 {project['business_type']}" if project.get("business_type") else "")
        )

        groups: dict[str, list[str]] = {status: [] for status in _CHECK_LABELS}
        checks = report["checks"]
        if not isinstance(checks, list) or not any(
            check["id"] == "project_binding" and check["status"] == "pass" for check in checks
        ):
            raise ValueError("缺少通过核验的项目登记检查")
        for check in checks:
            if check["status"] != "pass":
                groups[check["status"]].append(check["label"])
        lines.append(
            "体检："
            + " · ".join(
                f"{label} {len(groups[status])}" for status, label in _CHECK_LABELS.items()
            )
        )
        for check in checks:
            if check["status"] == "blocked":
                lines.append(f"  阻断 {check['label']}：{check_summary(report, check)}")
        lines.extend(f"  冲突：{reason}" for reason in report["conflicts"])

        labels = candidate_labels(report)
        handoff, hint = checked_guidance(report, bool(groups["blocked"]))
        if labels:
            hint += REVIEW_HINT
        pointers = report["resume_pointers"]
        missions = pointers["missions"]

        details: list[str] = []
        details.append(f"交接：{handoff}")
        details.append(f"阶段：{report['stage']} · 动作：{report['next_action']}")
        details.append(f"下一步：{hint}")
        for row in missions:
            label = labels.get(row["mission_id"])
            if label:
                details.append(
                    f"  {label} · 原请求 {row['request_id'] or '—'} · 原工单 {row['mission_id']}"
                )
                if row["resume_action"] == "REVIEW_HANDOFF_EVIDENCE":
                    details.append("  待核原因：" + " ".join(row["workstation_status"].split()))
            else:
                line = f"  原请求 {row['request_id'] or '—'} · 原工单 {row['mission_id']} · {row['state']}"
                if show_mission_action(report, row):
                    line += f" · {row['workstation_status']} · {row['resume_action']}"
                details.append(line)
            if row["run_id"] or row["checkpoint_id"]:
                details.append(
                    f"  原 Run {row['run_id'] or '—'} · 断点 {row['checkpoint_id'] or '—'}"
                )
                checkpoint_summary = " ".join(row["checkpoint_summary"].split())
                if checkpoint_summary:
                    details.append(f"  历史断点引用：『{checkpoint_summary}』")
            if show_station(handoff, row):
                details.append(f"  原工位 {row['workstation_path']}")
                if row.get("scope_paths"):
                    details.append("  原批准范围 " + "、".join(str(p) for p in row["scope_paths"]))
                if row.get("acceptance_criteria"):
                    details.append("  原验收标准 " + "；".join(str(a) for a in row["acceptance_criteria"]))
                if row["resume_action"] in {"RESUME_WORKSTATION", "FIX_AND_RESUBMIT"}:
                    details.append("  " + (resume_hold(report) or "当前会话已核验，待本人确认沿原单办理。"))
        for note in pointers["open_notes"]:
            details.append(f"  待澄清原话 {note['note_id']} · 请求 {note['request_id']}")
        for item in pointers["open_triage_items"]:
            details.append(f"  待分诊 {item['item_id']} · 请求 {item['request_id']}")
        for card in pointers["pending_scope_cards"]:
            details.append(f"  待审批范围卡第 {card['revision']} 版 · 请求 {card['request_id']}")

        role = report["role"]
        details.append(
            f"岗位角色：{role['role_id']}（依据：{role['selection_basis']}；执行栈参考：{role['stack_execution_role']}）"
        )
        for check in checks:
            if check["status"] == "blocked":
                continue
            if (
                handoff == "无法核验"
                and report["zero_orders"] is True
                and check["id"] == "ledger_and_orders"
                and check["status"] == "pass"
            ):
                continue
            details.append(f"  [{check['status']}] {check['label']}：{check_summary(report, check)}")
        for key, prefix in (("specifications", "当前登记 "), ("handoff_specifications", "交接规范 ")):
            for spec in report[key]["applicable"]:
                details.append(f"  {prefix}{spec['spec_id']} {spec['version']} · {spec['status']}")
        if report["specifications"]["missing"]:
            details.append("  缺项 " + "、".join(report["specifications"]["missing"]))
        details.extend("  " + note for note in baseline_notes(report["specifications"]))
        for row in missions:
            for spec in row["approved_specifications"]:
                details.append(
                    f"  原卡规范（原工单 {row['mission_id']}） {spec['spec_id']} {spec['version']} · "
                    f"{row['specification_verification']}"
                )
            details.append(f"  {row['mission_id']} · {order_specification_note(row)}")
        if report["suggested_docs"]:
            details.append("建议优先阅读：" + "、".join(report["suggested_docs"]))
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) else "体检报告缺字段或含未识别的状态"
        # Incomplete details must not leave an earlier positive handoff or instruction visible.
        return "\n".join(
            [*lines, f"交接：无法判定，{reason}。", "下一步：停在原工程，核对原始体检报告。"]
        )
    return "\n".join([*lines, *details])
