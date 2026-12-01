"""auto_pm.ui.cli.git_hook - Git 提交硬锁门禁命令行组"""

from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.console import Console

from auto_pm.app_context import AppContext
from auto_pm.infrastructure.git_hook_enforcer import (
    StagedSnapshotError,
    enforce_commit_msg,
    enforce_pre_commit,
    enforce_release_ledger_gate,
    get_staged_snapshot,
)
from auto_pm.infrastructure.git_hook_lifecycle import disable_hooks, inspect_hooks, install_hooks
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import require_runtime_identity_for_workspace

console = Console()


def _workspace(ctx: click.Context) -> Path:
    app_ctx: AppContext = ctx.obj
    return Path(app_ctx.workspace_root)


def _control_root(ctx: click.Context) -> Path:
    app_ctx: AppContext = ctx.obj
    return Path(app_ctx.control_root)


def make_stdio_encoding_safe() -> None:
    """让钩子输出里的 emoji 在 GBK 等窄编码终端上也不抛 UnicodeEncodeError（TD-SW008-015）。

    钩子（``git_hook_enforcer`` / ``plc_doc_hook``）直接 ``print`` 带 ❌⚠️🔍 的提示；终端编码编不出来时，
    默认的 ``errors="strict"`` 会让整个提交钩子崩掉，把“提示”变成“事故”。只改错误处理方式（编不出的字符
    换成 ``?``），不改编码本身，所以 UTF-8 终端输出一字不变。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue  # pytest capture 等没有 reconfigure 的流
        try:
            reconfigure(errors="replace")  # lenient-decode: this is the OUTPUT error handler (characters the terminal cannot encode), not a decode of input
        except (ValueError, OSError):
            pass


@click.group(name="git-hook")
def git_hook_group() -> None:
    """Git 提交硬锁物理门禁 (Git Hook Enforcer)"""
    make_stdio_encoding_safe()


@git_hook_group.command(name="pre-commit")
@click.pass_context
def cmd_pre_commit(ctx: click.Context) -> None:
    """执行 pre-commit 台账一致性校验。"""
    ws = _workspace(ctx)
    ctrl = _control_root(ctx)
    code = enforce_pre_commit(ws, control_root=ctrl)
    if code != 0:
        ctx.exit(code)


@git_hook_group.command(name="release-gate")
@click.pass_context
def cmd_release_gate(ctx: click.Context) -> None:
    """执行发布前全局台账一致性校验。"""
    ctrl = _control_root(ctx)
    code = enforce_release_ledger_gate(ctrl)
    if code != 0:
        ctx.exit(code)


@git_hook_group.command(name="commit-msg")
@click.argument("msg_file", type=CallerPath(exists=True))
@click.pass_context
def cmd_commit_msg(ctx: click.Context, msg_file: str) -> None:
    """执行 commit-msg 生产代码关联单据强校验。"""
    ws = _workspace(ctx)
    ctrl = _control_root(ctx)
    code = enforce_commit_msg(ws, Path(msg_file), control_root=ctrl)
    if code != 0:
        ctx.exit(code)


@git_hook_group.command(name="preflight")
@click.argument("msg_file", type=CallerPath(exists=True, path_type=Path))
@click.pass_context
def cmd_preflight(ctx: click.Context, msg_file: Path) -> None:
    """以同一个不可变暂存快照执行提交前只读预检。"""
    ws = _workspace(ctx)
    ctrl = _control_root(ctx)
    try:
        staged_snapshot = get_staged_snapshot(ws)
    except StagedSnapshotError as error:
        console.print(f"[red]错误: 无法读取 Git 暂存区: {error}[/red]")
        ctx.exit(1)

    pre_commit_code = enforce_pre_commit(ws, staged_snapshot, control_root=ctrl)
    commit_msg_code = enforce_commit_msg(ws, msg_file, staged_snapshot, control_root=ctrl)
    if pre_commit_code != 0:
        ctx.exit(pre_commit_code)
    if commit_msg_code != 0:
        ctx.exit(commit_msg_code)


@git_hook_group.command(name="install")
@click.pass_context
def cmd_install(ctx: click.Context) -> None:
    """安装/激活工作区 Git 物理门禁钩子 (.git/hooks/pre-commit 与 commit-msg)。"""
    require_runtime_identity_for_workspace(ctx)
    result = install_hooks(_workspace(ctx), scope="workspace")
    if not result["success"]:
        raise click.ClickException(result["message"])
    click.echo(result["message"])


@git_hook_group.command(name="status")
@click.pass_context
def cmd_status(ctx: click.Context) -> None:
    """查看当前仓库的 Git 钩子及生效位置。"""
    result = inspect_hooks(_workspace(ctx))
    if not result["success"]:
        raise click.ClickException(result["message"])
    click.echo(result["message"])


@git_hook_group.command(name="uninstall")
@click.pass_context
def cmd_uninstall(ctx: click.Context) -> None:
    """停用当前工作区安装的 pre-commit 和 commit-msg 门禁。"""
    require_runtime_identity_for_workspace(ctx)
    result = disable_hooks(_workspace(ctx), scope="workspace")
    if not result["success"]:
        raise click.ClickException(result["message"])
    click.echo(result["message"])
