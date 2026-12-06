"""Owner controls for the studio, including recovery with the business ledger offline."""

from __future__ import annotations

import json

import click

from auto_pm.application.core.studio_state_service import (
    StudioStateError,
    require_owner_session,
    studio_history,
    studio_status,
    transition,
)
from auto_pm.ui.cli.approval_pin import control_root, read_approval_pin


@click.group(name="studio")
def studio_group():
    """查看营业状态、暂停、恢复或进入限定工程的本人维修。"""


def _show(ctx, query):
    try:
        value = query(control_root(ctx))
    except StudioStateError as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps(value, ensure_ascii=False))


@studio_group.command("status")
@click.pass_context
def status(ctx):
    """查看当前有效营业状态。"""
    _show(ctx, studio_status)


@studio_group.command("history")
@click.pass_context
def history(ctx):
    """查看独立于业务账本的状态与维修记录。"""
    _show(ctx, studio_history)


def _owner_action(ctx, project, action, **options):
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
def enter(ctx, project, reason, condition, target):
    """按本人声明的工程与目标冻结业务并进入维修。"""
    _owner_action(
        ctx, project, "enter-maintenance", reason=reason, condition=condition, target=target
    )


def _simple_owner_command(action, help_text):
    @click.command(name=action, help=help_text)
    @click.option("--project", required=True)
    @click.pass_context
    def command(ctx, project):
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
def preview_hooks_command(ctx, project):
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
