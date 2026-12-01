"""Inspect and pause professional workbench synchronization for one workspace."""

import json

import click

from auto_pm.app_context import AppContext
from auto_pm.application.core.paths import get_config_file_path
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.db.connection import DatabaseManager
from auto_pm.infrastructure.git_hook_lifecycle import inspect_hooks
from auto_pm.infrastructure.workspace_data import workspace_data_root
from auto_pm.infrastructure.workspace_management import (
    management_paused,
    pause_preference,
    set_management_paused,
)


@click.group("management")
def management_group() -> None:
    """查看或暂停当前工作空间的专业工作台监听和自动同步。"""


def _report(ctx: AppContext, as_json: bool, *, paused: bool | None = None) -> None:
    workspace = ctx.paths.workspace_root
    if not workspace.is_dir():
        raise click.ClickException(f"工作空间目录不存在：{workspace}")
    try:
        if paused is not None:
            set_management_paused(workspace, paused)
        current = management_paused(workspace)
        data_root = workspace_data_root(workspace)
        marker = pause_preference(workspace)
        index_path = DatabaseManager(str(workspace)).db_path
    except (OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error
    try:
        ledger = str(ContinuityStore(ctx.control_root).db_path)
        ledger_error = ""
    except (ContinuityStoreError, OSError) as error:
        ledger = None
        ledger_error = str(error)

    hooks = inspect_hooks(workspace)
    status = dict(
        paused=current, workspace_root=str(workspace), data_root=str(data_root),
        preference_file=str(marker), workspace_preference_file=get_config_file_path(),
        index_path=index_path, ledger_path=ledger, ledger_error=ledger_error, git_hooks=hooks,
    )
    if as_json:
        click.echo(json.dumps(status, ensure_ascii=False))
        return
    click.echo(f"工作空间 {workspace}")
    click.echo(f"专业工作台自动同步{'已暂停' if current else '已启用'}。")
    click.echo("关闭窗口会停止该窗口的监听。暂停设置在重新打开后继续生效。")
    click.echo("已打开的窗口约 2 秒内读取设置。已开始的同步可以完成。")
    click.echo(f"当前目录的 Git 钩子：{hooks['message']}")
    click.echo("查看子项目钩子可用 auto-pm project hooks status 项目编号。")
    click.echo("停用子项目钩子用 auto-pm project hooks uninstall 项目编号，工作区门禁用 auto-pm git-hook uninstall。")
    click.echo("卸载前可先停用对应的 Git 钩子，再用安装时的 Python 执行 -m pip uninstall auto-pm。")
    click.echo(f"保留的工作空间数据目录：{data_root}")
    click.echo(f"索引：{index_path}")
    click.echo(f"账本：{ledger or ledger_error}")
    click.echo(f"本空间暂停设置：{marker}")
    click.echo(f"用户工作空间偏好：{get_config_file_path()}")


@management_group.command("status")
@click.option("--json", "as_json", is_flag=True)
@click.pass_obj
def management_status(ctx: AppContext, as_json: bool) -> None:
    """查看同步设置、Git 钩子和卸载后保留的数据位置。"""
    _report(ctx, as_json)


@management_group.command("pause")
@click.option("--json", "as_json", is_flag=True)
@click.pass_obj
def management_pause(ctx: AppContext, as_json: bool) -> None:
    """暂停本空间的专业工作台监听与自动同步，跨重启有效。"""
    _report(ctx, as_json, paused=True)


@management_group.command("resume")
@click.option("--json", "as_json", is_flag=True)
@click.pass_obj
def management_resume(ctx: AppContext, as_json: bool) -> None:
    """恢复本空间专业工作台的监听和自动同步。"""
    _report(ctx, as_json, paused=False)
