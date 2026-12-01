"""Authorization and user-visible receipts shared by the change CLI and workbench."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from auto_pm.domain.change.constants import APPROVING_STATUSES, STATUS_LABELS
from auto_pm.ui.cli.approval_pin import (
    approval_pin_enforced,
    refuse_agent_approval,
    require_approval_pin,
)
from auto_pm.ui.cli.runtime_identity_guard import require_runtime_identity_for_change

if TYPE_CHECKING:
    from auto_pm.domain.change.change_service import ChangeTransitionResult


def authorize_transition(
    ctx: click.Context, change_number: str, target: str, project_id: str | None,
    approver: str, evidence: str = "", *, gui: bool = False,
) -> str:
    root = ctx.find_root().obj.workspace_root
    if target in APPROVING_STATUSES:
        refuse_agent_approval(f"批准变更单 {change_number}", evidence)
        if gui and approval_pin_enforced(root):
            raise click.ClickException(
                "已启用批准口令。请本人在终端运行 auto-pm change transition，"
                f"指定变更单 {change_number} 和目标状态 {target} 并输入口令。"
            )
        proof = require_approval_pin(
            root, summary=f"批准变更单 {change_number}", purpose="change-approve",
            subject=f"{project_id or ''}:{change_number}", approver=approver,
        )
        if proof is not None:
            approver = proof.approver
    elif target == "completed":
        refuse_agent_approval(f"把变更单 {change_number} 推到完成", evidence)
    require_runtime_identity_for_change(ctx, change_number, project_id)
    return approver


def receipt_message(result: ChangeTransitionResult) -> str:
    receipt = result.receipt
    if result.outcome == "already_completed":
        action = "此前已完成"
    elif receipt.to_status == "completed":
        action = "已完成"
    else:
        action = "已转为" + STATUS_LABELS.get(receipt.to_status, receipt.to_status)
    return f"{receipt.change_number} {action}（记录 #{receipt.id}，操作人 {receipt.approver}，{receipt.transition_date}）。"


def audit_transition(result: ChangeTransitionResult, approver: str, evidence: str = "") -> None:
    if result.outcome == "changed":
        from auto_pm.logging.audit import audit_log

        audit_log(
            "change_transition", change_number=result.receipt.change_number,
            new_status=result.receipt.to_status, approver=approver,
            approval_evidence_ref=evidence, receipt_id=result.receipt.id,
        )


def missing_change(change_number: str) -> str:
    return f"找不到变更单 {change_number}。请核对工作空间、项目编号和变更单号。"
