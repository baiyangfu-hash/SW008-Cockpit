"""Render one in-memory onboarding result. No discovery, model calls or writes."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from auto_pm.application.core.agent_onboard_service import SCHEMA_VERSION
from auto_pm.application.core.project_specification import baseline_notes, order_specification_note
from auto_pm.ui.cli.onboard_candidates import (
    REVIEW_HINT,
    CandidateMismatchError,
    candidate_labels,
    check_summary,
    show_mission_action,
)
from auto_pm.ui.cli.onboard_summary import (
    _CHECK_LABELS,
    _PROJECT_SOURCES,
    checked_guidance,
    matching_stage,
    resume_hold,
    show_station,
)

_TITLE = "# 驾驶舱入门体检报告 · 现有检查覆盖版"
_LIMIT = "仅统计本次检查记录。未扫描文档全文，未做完整阶段分级或跨来源去重，实际问题总数未知。"
_LABELS = {"pass": "通过", **_CHECK_LABELS}
_CHECKS = (
    "project_binding",
    "control_root_identity",
    "git_isolation_readiness",
    "ledger_and_orders",
    "approval_proof",
    "spec_vault",
    "remote_gates",
)
_DOC = {
    "verified": "已核验",
    "unverified": "未核验",
    "not_applicable": "不适用",
    "version_verified": "仅核验版本",
    "missing_document": "原文缺失",
    "unreadable_document": "原文不可读",
    "missing_snapshot": "缺少固定快照",
    "unknown_version": "版本未知",
    "version_mismatch": "版本不符",
    "id_mismatch": "编号不符",
}


def _quote(value: str) -> str:
    """Keep even multiline ledger text inside one literal Markdown span."""
    text = " ".join(value.split())
    text = "".join(c if c.isprintable() else " " for c in text)
    if not text.strip():
        return "未知"
    fence = "`" * (1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def unavailable_report(reason: str) -> str:
    return (
        f"{_TITLE}\n\n## §0 体检未完成\n\n"
        f"无法核验。阶段、交接和检查计数未知。原因为 {_quote(reason)}。\n\n"
        "下一步：停在原工程，核对登记、身份和原始体检证据。"
    )


def _specs(label: str, data: dict[str, Any]) -> list[str]:
    status = data["verification"]
    source = {"unbound": "未绑定", "unreadable": "不可读", "readable": "索引可读"}[
        data["source_status"]
    ]
    if status == "verified" and (
        data["source_status"] != "readable"
        or not data["applicable"]
        or data["missing"]
        or any(item["status"] != "verified" for item in data["applicable"])
    ):
        raise ValueError
    lines = [f"- {label} · {source} · {_DOC[status]}"]
    for item in data["applicable"]:
        lines.append(
            f"  - {_quote(item['spec_id'])} 版本 {_quote(item['version'])} · {_DOC[item['status']]}（{item['status']}）"
        )
    listed = {item["spec_id"] for item in data["applicable"] if item["status"] != "verified"}
    for missing in data["missing"]:
        if missing in listed:
            continue
        lines.append(f"  - 缺项 {_quote(missing)}")
    return lines


def render_report(report: dict[str, Any]) -> str:
    try:
        return _render(report)
    except CandidateMismatchError as error:
        return unavailable_report(str(error))
    except (KeyError, TypeError, AttributeError, ValueError):
        return unavailable_report("体检证据缺失、矛盾或状态未识别")


def _render(r: dict[str, Any]) -> str:
    project, boundary, pointers, role = (
        r["project"],
        r["read_boundary"],
        r["resume_pointers"],
        r["role"],
    )
    checks = {item["id"]: item for item in r["checks"]}
    if (
        r["schema_version"] != SCHEMA_VERSION
        or r["read_only"] is not True
        or boundary["workspace_and_ledger_mutated"] is not False
        or boundary["ephemeral_temp_snapshot_cleaned"] is not True
        or len(checks) != len(r["checks"])
        or set(checks) != set(_CHECKS)
        or checks["project_binding"]["status"] != "pass"
        or any(not project[key].strip() for key in ("name", "project_id", "binding_identity"))
        or not isinstance(r["conflicts"], list)
        or not matching_stage(r["stage"], r["next_action"])
    ):
        raise ValueError
    source = _PROJECT_SOURCES[project["source"]]
    if (
        boundary["mode"]
        not in {"no_ledger_zero_io", "ephemeral_temp_snapshot_cleaned", "unreadable"}
        or (boundary["mode"] == "unreadable") != (r["zero_orders"] is None)
        or bool(r["conflicts"]) != (r["stage"] == "conflict")
        or checks["remote_gates"]["status"] != "unchecked"
        or any(item["observed_at"] != r["observed_at"] for item in checks.values())
        or project["approval_readiness"] not in {"PIN_REQUIRED", "BLOCKED", "LEGACY_CONFIRMATION"}
    ):
        raise ValueError
    counts = Counter(item["status"] for item in checks.values())
    if not counts.keys() <= _LABELS.keys():
        raise ValueError
    labels = candidate_labels(r)
    handoff, hint = checked_guidance(r, bool(counts["blocked"]), blocked_hint="先核对本节阻断项。")
    if labels:
        hint += REVIEW_HINT
    lines = [
        _TITLE,
        "",
        "## §0 结论",
        "",
        f"当前阶段 {_quote(r['stage'])} · 交接：{_quote(handoff)}",
        "",
        f"本次 {len(checks)} 条检查记录中，"
        + " · ".join(f"{label} {counts[key]} 项" for key, label in _LABELS.items() if counts[key]),
        "",
        _LIMIT,
        "未核验、不适用与提醒均不折算为通过。检查通过不授予执行权限。",
        "",
    ]
    for key in _CHECKS:
        item = checks[key]
        if item["status"] in ("blocked", "warn"):
            lines.append(f"- {_LABELS[item['status']]} · {_quote(item['label'])}（见 §5）")
    lines.extend(
        [
            "",
            f"下一步：{hint}",
            "",
            "## §1 工程身份",
            "",
            f"项目 {_quote(project['project_id'])} · {_quote(project['name'])} · {source} · 技术栈 {_quote(project['stack'])}"
            + (f" · 业务类型 {_quote(project['business_type'])}" if project.get("business_type") else ""),
            "",
            f"观察时间 {_quote(r['observed_at'])}",
            "",
            "## §2 阶段与交接",
            "",
            f"阶段 {_quote(r['stage'])} · 账本动作 {_quote(r['next_action'])}。",
            "",
        ]
    )
    for row in pointers["missions"]:
        label = labels.get(row["mission_id"])
        if label:
            lines.append(
                f"- {label} · 原请求 {_quote(row['request_id'])} · 原工单 {_quote(row['mission_id'])}"
            )
            if row["resume_action"] == "REVIEW_HANDOFF_EVIDENCE":
                lines.append(f"  - 待核原因 {_quote(row['workstation_status'])}")
        else:
            lines.append(
                f"- 原请求 {_quote(row['request_id'])} · 原工单 {_quote(row['mission_id'])} · {_quote(row['state'])}"
            )
            if show_mission_action(r, row):
                lines.append(
                    f"  - 交接状态 {_quote(row['workstation_status'])} · 账本记录 {_quote(row['resume_action'])}"
                )
        if row["run_id"] or row["checkpoint_id"]:
            lines.append(
                f"  - 原 Run {_quote(row['run_id'])} · 断点 {_quote(row['checkpoint_id'])}"
            )
        if row["checkpoint_summary"]:
            lines.append(f"  - 历史断点引用 {_quote(row['checkpoint_summary'])}")
        if show_station(handoff, row):
            lines.append(f"  - 原工位 {_quote(row['workstation_path'])}")
            scope_paths = row.get("scope_paths") or ()
            declared_dirty = row.get("declared_dirty_paths") or ()
            acceptance = row.get("acceptance_criteria") or ()
            if scope_paths:
                lines.append(
                    "  - 原批准范围 " + "、".join(_quote(str(p)) for p in scope_paths)
                )
            if declared_dirty:
                lines.append(
                    "  - 原申报改动清单 " + "、".join(_quote(str(p)) for p in declared_dirty)
                )
            if acceptance:
                lines.append(
                    "  - 原验收标准 " + "；".join(_quote(str(a)) for a in acceptance)
                )
            if row["resume_action"] in {"RESUME_WORKSTATION", "FIX_AND_RESUBMIT"}:
                hold = resume_hold(r)
                if hold:
                    lines.append(f"  - {hold}")
                    continue
                lines.append(
                    "  - 续办指引：当前主办和租约已核验。经本人确认后，仅在原工位按原批准范围完成未完步骤，"
                    "不新建工单、不重做已完成断点，无需对此原单重走 `agent clarify`。"
                )
                owner = row["workstation_owner"]
                checkpoint_cmd = (
                    f"continuity checkpoint create --checkpoint-id <新断点ID>"
                    f" --run-id {row['run_id']} --owner {owner} --lease-wallet"
                    " --summary <摘要> --evidence <证据> --idempotency-key <幂等键>"
                )
                lines.append(
                    f"  - 断点与交件边界：阶段完成后可用 {_quote(checkpoint_cmd)} 记录新断点；"
                    "正式交件使用 `agent desk submit`。执行前若工作室暂停、凭据或租约失效，请停下并重新核验。"
                )
    lines.extend(
        [
            "",
            "## §3 只读边界",
            "",
            _quote(boundary["summary"]),
            "",
            "## §4 检查覆盖",
            "",
            "下节列出全部现有检查。以下仅为建议阅读入口，正文覆盖率未知。",
            "",
        ]
    )
    lines.extend([f"- {_quote(doc)}" for doc in r["suggested_docs"]] or ["未列出建议入口。"])
    lines.extend(["", "## §5 检查结果", ""])
    for key in _CHECKS:
        item = checks[key]
        summary = check_summary(r, item)
        if key == "ledger_and_orders" and r["zero_orders"] is True and handoff == "无法核验":
            summary = "存在冲突，不能判定当前项目的待办情况。"
        lines.append(f"- {_LABELS[item['status']]} · {_quote(item['label'])} · {_quote(summary)}")
    lines.extend(
        [
            "",
            "## §6 岗位建议",
            "",
            f"岗位 {_quote(role['role_id'])} · 依据 {_quote(role['selection_basis'])} · 执行栈参考 {_quote(role['stack_execution_role'])}",
            "",
            "## §7 待确认",
            "",
        ]
    )
    pending = []
    for key, label, field in (
        ("open_notes", "待澄清", "note_id"),
        ("open_triage_items", "待分诊", "item_id"),
        ("pending_scope_cards", "待批范围卡版本", "revision"),
    ):
        for row in pointers[key]:
            pending.append(
                f"- {label} {_quote(str(row[field]))} · 请求 {_quote(row['request_id'])}"
            )
    if r["next_action"] == "CONFIRM_ORIGINAL_MISSION":
        pending.append("- §2 中有多个候选，请本人确认原工单。")
    lines.extend(
        pending
        or ["仅依据当前账本，未列出额外确认项。" if handoff != "无法核验" else "待确认项未知。"]
    )
    lines.extend(["", "## §8 已知矛盾", ""])
    lines.extend(
        [f"- {_quote(reason)}" for reason in r["conflicts"]]
        or ["现有检查未列出冲突，文档间矛盾未知。"]
    )
    lines.extend(
        [
            "",
            "## §9 风险与依赖",
            "",
            "以 §5 的阻断、提醒和未核验项为限。其他依赖未经扫描。",
            "",
            "## §10 规范与审批",
            "",
            f"- 审批准备状态 {_quote(project['approval_readiness'])}。登记依据与核对提示见 §5。具体任务仍须核对原审批。",
        ]
    )
    lines.extend(_specs("工程规范（当前登记）", r["specifications"]))
    specs = r["specifications"]
    lines.extend(f"  - {note}" for note in baseline_notes(specs))
    if specs["source_status"] == "unbound":
        lines.append(
            "  - 建立 Git 仓库不会自动绑定规范库。本人可在工程中心选择「绑定只读规范库…」，该设置由当前用户的工程共用。"
        )
    elif specs.get("source") == "external" and specs["verification"] == "unverified":
        if specs["source_status"] == "unreadable":
            lines.append("  - 已绑定只读规范库，但索引不可读。请核对原绑定目录和索引。")
        elif any(item["status"] != "verified" for item in specs["applicable"]):
            lines.append("  - 已绑定只读规范库。请按上述编号和版本核对索引指向的原文。")
    if project["stack"] == "unknown" and not project.get("business_type"):
        lines.append("  - 技术栈未确定，实际业务适用域待确认。Python 和 PLC 仅为本次检查范围。")
    lines.extend(_specs("交接规范", r["handoff_specifications"]))
    for row in pointers["missions"]:
        lines.append(f"- 原工单 {_quote(row['mission_id'])} · {order_specification_note(row)}")
        for spec in row["approved_specifications"]:
            lines.append(
                f"- 原工单 {_quote(row['mission_id'])} · {_quote(spec['spec_id'])} 版本 {_quote(spec['version'])} · {_DOC[row['specification_verification']]}"
            )
    lines.extend(
        [
            "",
            "## §11 模型判断",
            "",
            "本报告不生成模型判断。补充解读须在报告外单列，不改变事实或权限。",
            "",
            "## §12 需求关联",
            "",
            "预留。未自动建立需求关联。",
        ]
    )
    return "\n".join(lines)
