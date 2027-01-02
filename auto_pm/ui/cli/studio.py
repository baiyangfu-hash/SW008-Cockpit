"""Owner controls for the studio, including recovery with the business ledger offline."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from auto_pm.application.core.personal_project import (
    REGISTRY,
    personal_project_mapping,
    require_not_deleted_team_registry,
)
from auto_pm.application.core.studio_state_service import (
    require_owner_session,
    studio_history,
    studio_status,
    transition,
)
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.business_type import (
    CONTROLLED_BUSINESS_TYPES,
    InvalidBusinessTypeError,
    business_type_label,
)
from auto_pm.infrastructure.personal_workspace import (
    CONTROLLED_PERSONAL_STACKS,
    PersonalWorkspaceError,
    has_git_boundary,
    personal_state_root,
    read_personal_business_type,
    read_personal_stack,
    register_personal_business_type,
    register_personal_stack,
    register_personal_workspace,
)
from auto_pm.infrastructure.studio_journal import StudioStateError
from auto_pm.ui.cli.approval_pin import control_root, read_approval_pin


@click.group(name="studio")
def studio_group() -> None:
    """查看营业状态、暂停、恢复或进入限定工程的本人维修。"""


def _show(ctx: click.Context, query: Callable[[Path], object]) -> None:
    try:
        value = query(control_root(ctx))
    except StudioStateError as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps(value, ensure_ascii=False))


@studio_group.command("open")
@click.option(
    "--business-type",
    type=click.Choice(tuple(CONTROLLED_BUSINESS_TYPES)),
    default=None,
    help="显式登记受控业务类型（如 spec_center=规范中心）；不批准变更也不发布规范快照",
)
@click.option(
    "--stack",
    type=click.Choice(tuple(sorted(CONTROLLED_PERSONAL_STACKS)), case_sensitive=False),
    default=None,
    help="显式确认个人工程技术栈（python/plc）；仅写入个人工作区，与 --business-type 互斥",
)
@click.pass_context
def open_workspace(ctx: click.Context, business_type: str | None, stack: str | None) -> None:
    """本人显式绑定当前本地工程目录为个人工作区（不修改工程内文件）。"""
    app_ctx = ctx.find_root().obj
    workspace = Path(app_ctx.workspace_root).resolve()
    root = control_root(ctx).resolve()
    if workspace != root:
        raise click.ClickException("请直接对原工程目录执行 studio open，不要拆分 --control-root。")
    if business_type is not None and stack is not None:
        raise click.ClickException("受控业务类型与显式技术栈互斥，不能同时指定。")
    try:
        require_owner_session()
        if not root.is_dir():
            raise PersonalWorkspaceError(f"工程目录不存在：{root}")
        if os.path.lexists(root / REGISTRY):
            if business_type is not None or stack is not None:
                raise PersonalWorkspaceError(
                    "团队受管工作空间请在原团队名册中核对工程类型或技术栈，不通过个人工作区入口覆盖。"
                )
            ids = list(WorkspaceContextService(str(root)).registered_project_ids())
            payload: dict[str, object] = {
                "schema_version": "studio-open.v1",
                "mode": "team_registered",
                "workspace_root": str(root),
                "personal_state_root": "",
                "project_id": ids[0] if len(ids) == 1 else "",
                "project_ids": ids,
                "has_git": has_git_boundary(root),
            }
            click.echo(json.dumps(payload, ensure_ascii=False))
            return
        require_not_deleted_team_registry(root)
        if not os.path.lexists(root / ".git") and has_git_boundary(root):
            raise PersonalWorkspaceError("此目录位于已有 Git 仓库内部，请直接对 Git 仓库根目录执行 studio open。")
        # Preserve the replaced-checkout guard. Only the registration service publishes.
        personal_state_root(root, include_detached=True)
        slot = register_personal_workspace(root, business_type=business_type, stack=stack)
        effective_type = read_personal_business_type(slot)
        effective_stack = read_personal_stack(slot)
        mapping = personal_project_mapping(root)
        if mapping is None:
            raise PersonalWorkspaceError("个人工作区绑定完成后未能识别本地工程编号。")
    except (
        StudioStateError,
        PersonalWorkspaceError,
        InvalidBusinessTypeError,
        WorkspaceContextError,
        OSError,
    ) as error:
        raise click.ClickException(str(error)) from error
    has_git = (root / ".git").is_dir()
    mode = "personal_git" if has_git else "personal_plain_draft_only"
    next_command = (
        f'auto-pm -w "{root}" pm inbox note --project-id {mapping.project_id}'
        ' --title "<一句话需求>" --original-words "<原话>"'
        if has_git
        else f'auto-pm -w "{root}" pm drafts --project-id {mapping.project_id}'
    )
    payload = {
        "schema_version": "studio-open.v1",
        "mode": mode,
        "workspace_root": str(root),
        "personal_state_root": str(slot),
        "project_id": mapping.project_id,
        "project_ids": [mapping.project_id],
        "has_git": has_git,
        "stack": effective_stack,
        "business_type": effective_type,
        "business_type_label": business_type_label(effective_type),
        "next_command": next_command,
    }
    click.echo(json.dumps(payload, ensure_ascii=False))


@studio_group.command("register-type")
@click.option("--type", "business_type", required=True, help="受控业务类型（如 spec_center）")
@click.pass_context
def register_type_command(ctx: click.Context, business_type: str) -> None:
    """显式登记受控业务类型（不批准变更，也不发布规范快照）。"""
    app_ctx = ctx.find_root().obj
    workspace = Path(app_ctx.workspace_root).resolve()
    root = control_root(ctx).resolve()
    if workspace != root:
        raise click.ClickException("请直接对原工程目录执行 studio register-type，不要拆分 --control-root。")
    try:
        require_owner_session()
        if not root.is_dir():
            raise PersonalWorkspaceError(f"工程目录不存在：{root}")
        if os.path.lexists(root / REGISTRY):
            raise PersonalWorkspaceError(
                "团队受管工作空间请在原团队名册中核对工程类型，不通过个人工作区入口覆盖。"
            )
        normalized = register_personal_business_type(root, business_type)
        mapping = personal_project_mapping(root)
        if mapping is None:
            raise PersonalWorkspaceError("未能识别已绑定的本地工程编号。")
    except (
        StudioStateError,
        PersonalWorkspaceError,
        InvalidBusinessTypeError,
        WorkspaceContextError,
        OSError,
    ) as error:
        raise click.ClickException(str(error)) from error
    payload = {
        "schema_version": "studio-business-type.v1",
        "workspace_root": str(root),
        "project_id": mapping.project_id,
        "business_type": normalized,
        "business_type_label": business_type_label(normalized),
        "approval_granted": False,
        "snapshot_published": False,
    }
    click.echo(json.dumps(payload, ensure_ascii=False))


@studio_group.command("register-stack")
@click.option("--stack", required=True, help="显式确认的工程技术栈（python/plc）")
@click.pass_context
def register_stack_command(ctx: click.Context, stack: str) -> None:
    """显式确认当前个人工程的技术栈（仅写入个人工作区，不修改原工程文件，也不授予审批）。"""
    app_ctx = ctx.find_root().obj
    workspace = Path(app_ctx.workspace_root).resolve()
    root = control_root(ctx).resolve()
    if workspace != root:
        raise click.ClickException("请直接对原工程目录执行 studio register-stack，不要拆分 --control-root。")
    try:
        require_owner_session()
        if not root.is_dir():
            raise PersonalWorkspaceError(f"工程目录不存在：{root}")
        if os.path.lexists(root / REGISTRY):
            raise PersonalWorkspaceError(
                "团队受管工作空间请在原团队名册中核对工程技术栈，不通过个人工作区入口覆盖。"
            )
        normalized = register_personal_stack(root, stack)
        mapping = personal_project_mapping(root)
        if mapping is None:
            raise PersonalWorkspaceError("未能识别已绑定的本地工程编号。")
    except (
        StudioStateError,
        PersonalWorkspaceError,
        WorkspaceContextError,
        OSError,
    ) as error:
        raise click.ClickException(str(error)) from error
    payload = {
        "schema_version": "studio-stack.v1",
        "workspace_root": str(root),
        "project_id": mapping.project_id,
        "stack": normalized,
        "approval_granted": False,
        "workspace_mutated": False,
    }
    click.echo(json.dumps(payload, ensure_ascii=False))


@studio_group.command("status")
@click.pass_context
def status(ctx: click.Context) -> None:
    """查看当前有效营业状态。"""
    _show(ctx, studio_status)


@studio_group.command("history")
@click.pass_context
def history(ctx: click.Context) -> None:
    """查看独立于业务账本的状态与维修记录。"""
    _show(ctx, studio_history)


def _owner_action(ctx: click.Context, project: str, action: str, **options: Any) -> None:
    root = control_root(ctx)
    try:
        require_owner_session()
        pin = read_approval_pin(root, summary=f"工程 {project} 将执行工作室操作 {action}。")
        result = transition(root, project_id=project, action=action, pin=pin, **options)
    except StudioStateError as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps(result, ensure_ascii=False))


@studio_group.command("enter-maintenance")
@click.option("--project", required=True)
@click.option("--reason", required=True, help="故障及维修原因")
@click.option("--condition", required=True, help="本人核验的结束条件")
@click.option("--target", type=click.Choice(["hooks", "ledger"]), required=True)
@click.pass_context
def enter(
    ctx: click.Context, project: str, reason: str, condition: str, target: str
) -> None:
    """按本人声明的工程与目标冻结业务并进入维修。"""
    _owner_action(
        ctx, project, "enter-maintenance", reason=reason, condition=condition, target=target
    )


def _simple_owner_command(action: str, help_text: str) -> click.Command:
    @click.command(name=action, help=help_text)
    @click.option("--project", required=True)
    @click.pass_context
    def command(ctx: click.Context, project: str) -> None:
        _owner_action(ctx, project, action)

    return command


for name, description in (
    ("pause", "本人暂停营业，保留在办工作与断点。"),
    ("resume", "本人显式恢复营业。"),
    ("repair-hook", "在限定维修中恢复驾驶舱项目钩子，保留已有第三方钩子。"),
    ("disable-hook", "本人停用本次限定工程的驾驶舱专业钩子，保留团队钩子与账本。"),
    ("abandon-maintenance", "暂停本次维修并冻结原现场。仍需原范围复核才能恢复营业。"),
    ("end-maintenance", "本人确认结束条件，复核账本和钩子后回到暂停。"),
):
    studio_group.add_command(_simple_owner_command(name, description))


@studio_group.command("preview-hooks")
@click.option("--project", required=True, help="当前维修记录中的工程号")
@click.pass_context
def preview_hooks_command(ctx: click.Context, project: str) -> None:
    """只读查看原工程本次维修的钩子范围。"""
    import sqlite3
    from pathlib import Path

    from auto_pm.application.core.hook_repair_preview import preview_hooks

    options = ctx.find_root().params
    workspace = Path(options.get("workspace") or ".").absolute()
    control = Path(options.get("control_root") or workspace).absolute()
    try:
        report = preview_hooks(workspace, control, project)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, TypeError, KeyError, AttributeError) as error:
        # An unreadable legacy record can contain private paths, proof fields or malformed values.
        reason = str(error) if isinstance(error, StudioStateError) else "现场或旧记录无法安全核实，保留原件。"
        raise click.ClickException(reason) from error
    click.echo(json.dumps(report, ensure_ascii=False))
    if report["classification"] == "incomplete":
        ctx.exit(1)
