"""auto_pm.ui.cli.git_hook - Git 提交硬锁门禁命令行组"""

from __future__ import annotations

import shlex
import subprocess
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
from auto_pm.infrastructure.git_hook_install import (
    HookInstallError,
    hook_contents,
    hook_launcher_argv,
    install_owned_hooks,
    project_hooks_directory,
    workspace_hook_scripts,
)
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import check_workspace_runtime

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


@git_hook_group.command(name="professional-mode", hidden=True)
@click.argument("project_path", type=CallerPath(exists=True, file_okay=False, path_type=Path))
@click.pass_context
def professional_mode(ctx: click.Context, project_path: Path) -> None:
    """Read the original workspace policy for the optional professional quality hook."""
    from auto_pm.application.core.studio_state_service import professional_hook_paused

    root = _control_root(ctx).resolve()
    try:
        if professional_hook_paused(root, project_path):
            click.echo("PAUSED")
            return
    except (OSError, RuntimeError, ValueError) as error:
        raise click.ClickException(f"无法核实工程的自动检查状态：{error}") from error
    click.echo("RUN")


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


# Match only the exact two scripts generated before the wheel launcher was fixed.
_LEGACY_HOOK_DIGESTS = {
    "pre-commit": "810e675ac271e7cc8c963db17810e375ecb0b170b2d6cafe1988e8654373fdee",
    "commit-msg": "962db6a6fefc9110c17e5dd131a4a13e511fd584aedede8ca9454f9b972eb1d8",
}

def _installed_launcher() -> str:
    command = hook_launcher_argv()
    result = subprocess.run([*command, "git-hook", "--help"], capture_output=True, timeout=30)
    if result.returncode:
        raise HookInstallError(f"无法启动所选驾驶舱的 git-hook 命令：{command[0]}")
    return shlex.join(command)


@git_hook_group.command(name="install")
@click.option("--repair-existing", is_flag=True, help="仅核对并修复原工程已安装的两个受管钩子。")
@click.pass_context
def cmd_install(ctx: click.Context, repair_existing: bool) -> None:
    """安装工作区 Git 提交门禁，保留已有的自定义钩子。"""
    from auto_pm.application.core.studio_state_service import StudioStateError, hook_configuration_operation

    check_workspace_runtime(ctx)
    try:
        with hook_configuration_operation(_control_root(ctx), _workspace(ctx)):
            _install_workspace_hooks(ctx, repair_existing)
    except StudioStateError as error:
        raise click.ClickException(str(error)) from error


def _install_workspace_hooks(ctx: click.Context, repair_existing: bool) -> None:
    try:
        hooks_dir = project_hooks_directory(_workspace(ctx))
        if repair_existing:
            from auto_pm.application.core.project_service import ProjectService

            project = _workspace(ctx)
            service = ProjectService(str(_control_root(ctx)))
            if service.is_git_hooks_installed(str(project), include_earlier_portable=True):
                if hook_contents(hooks_dir / "commit-msg") is not None:
                    raise HookInstallError("专业 pre-commit 与另一 commit-msg 并存，请核对两者归属，已保留原配置。")
                raise HookInstallError(
                    "已识别专业项目提交钩子。请在专业窗口中选择此工程，进入设置的 Git 提交门禁区域核对状态，"
                    "需要更新时点击“安装门禁”。"
                )
        launcher = _installed_launcher()
        scripts = workspace_hook_scripts(launcher)
        changed = install_owned_hooks(
            hooks_dir, scripts, previous=_LEGACY_HOOK_DIGESTS, launcher=launcher.encode("utf-8"),
            require_existing=repair_existing,
        )
    except (OSError, HookInstallError, subprocess.TimeoutExpired) as error:
        raise click.ClickException(str(error)) from error
    if repair_existing:
        console.print("[green]已将原工作区钩子修复到当前驾驶舱。[/green]" if changed else
                      "[green]原工作区钩子已指向当前驾驶舱，无需修复。[/green]")
    else:
        console.print("[green]Git 提交门禁已启用。[/green]")
    for name in scripts:
        console.print(f"  - {name}: {hooks_dir / name}")
